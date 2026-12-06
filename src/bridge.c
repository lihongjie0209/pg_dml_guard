/* PostgreSQL owns all allocations and ERROR paths. Rust receives only values;
 * no PostgreSQL call or longjmp can cross a Rust stack frame. */
#include "postgres.h"
#include "fmgr.h"
#include "access/htup_details.h"
#include "access/genam.h"
#include "utils/fmgroids.h"
#include "access/table.h"
#include "access/tableam.h"
#include "utils/snapmgr.h"
#include "commands/extension.h"
#include "access/xact.h"
#include "catalog/dependency.h"
#include "catalog/indexing.h"
#include "catalog/objectaccess.h"
#include "utils/inval.h"
#include "catalog/namespace.h"
#include "catalog/pg_authid.h"
#include "catalog/pg_auth_members.h"
#include "utils/catcache.h"
#include "catalog/pg_class.h"
#include "catalog/pg_inherits.h"
#include "catalog/pg_trigger.h"
#include "commands/event_trigger.h"
#include "commands/trigger.h"
#include "executor/executor.h"
#include "executor/spi.h"
#include "miscadmin.h"
#include "nodes/parsenodes.h"
#include "optimizer/planner.h"
#include "parser/parsetree.h"
#include "tcop/utility.h"
#include "utils/acl.h"
#include "utils/builtins.h"
#include "utils/lsyscache.h"
#include "utils/memutils.h"
#include "utils/rel.h"
#include "utils/syscache.h"

PG_MODULE_MAGIC;
void _PG_init(void);
extern int64 guard_merge_limit(int64 current, int64 candidate);
extern uint64 guard_next_count(uint64 count);
extern bool guard_exceeded(uint64 count, int64 limit);

/* Shared by the outer statement and every synchronously nested executor. */
typedef struct Budget {
    MemoryContext context;
    int refs;
    int64 limits[2];
    uint64 counts[2];
    bool exceeded;
    Oid login;
    Oid effective;
} Budget;
typedef struct Entry {
    QueryDesc *query;
    Budget *budget;
    struct Entry *next;
    MemoryContextCallback cleanup;
    Oid marker_rel;
    ItemPointerData marker_tid;
    bool moving;
    bool counted;
} Entry;
static Entry *entries;
static Entry *active_entry;
static Budget *active_budget;
static Budget *procedure_budget;
static Budget *commit_budget;
static planner_hook_type prev_planner;
static object_access_hook_type prev_object_access;
static bool internal;
static bool preloaded;
static ExecutorStart_hook_type prev_start;
static ExecutorRun_hook_type prev_run;
static ExecutorFinish_hook_type prev_finish;
static ProcessUtility_hook_type prev_utility;

static Oid rules_oid(void) {
    Oid ns;
    if (!OidIsValid(get_extension_oid("pg_dml_guard", true))) return InvalidOid;
    ns = get_namespace_oid("dml_guard", true);
    return OidIsValid(ns) ? get_relname_relid("rules", ns) : InvalidOid;
}
static bool restricted(Budget *b) {
    return b && (b->limits[0] >= 0 || b->limits[1] >= 0);
}
static void budget_check(Budget *b) {
    if (b && b->exceeded)
        ereport(ERROR, (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
                        errmsg("pg_dml_guard: row budget exceeded"),
                        errdetail("The outer statement remains rejected even if a nested exception was caught.")));
}
/* has_privs_of_role treats superusers as members of every role. That is not
 * membership for this policy: the caller explicitly chooses protected roles. */
static bool member_of(Oid user, Oid role) {
    /* pg_auth_members traversal ignores both superuser status and INHERIT. */
    List *todo = list_make1_oid(user);
    int n;
    bool found = false;
    for (n = 0; n < list_length(todo); n++) {
        Oid current = list_nth_oid(todo, n);
        CatCList *members;
        int i;
        if (current == role) { found = true; break; }
        members = SearchSysCacheList1(AUTHMEMMEMROLE, ObjectIdGetDatum(current));
        for (i = 0; i < members->n_members; i++) {
            Form_pg_auth_members m = (Form_pg_auth_members) GETSTRUCT(&members->members[i]->tuple);
            if (!list_member_oid(todo, m->roleid)) todo = lappend_oid(todo, m->roleid);
        }
        ReleaseSysCacheList(members);
    }
    list_free(todo);
    return found;
}
static void read_limits(Oid login, Oid effective, int64 *limits) {
    Oid saved_user;
    int saved_sec;
    bool saved_internal = internal;
    uint64 i;
    limits[0] = limits[1] = -1;
    if (!OidIsValid(rules_oid())) return;
    internal = true;
    GetUserIdAndSecContext(&saved_user, &saved_sec);
    /* Read as the table owner so RLS/ACL or hostile search_path cannot alter
     * enforcement. All matching still uses the identities saved by the hook. */
    SetUserIdAndSecContext(BOOTSTRAP_SUPERUSERID, saved_sec | SECURITY_LOCAL_USERID_CHANGE);
    PG_TRY(); {
        if (SPI_connect() != SPI_OK_CONNECT) elog(ERROR, "SPI_connect failed");
        if (SPI_execute("SELECT role_oid, max_update_rows, max_delete_rows FROM dml_guard.rules", true, 0) != SPI_OK_SELECT)
            elog(ERROR, "could not read pg_dml_guard rules");
        for (i = 0; i < SPI_processed; i++) {
            bool isnull;
            Oid role = DatumGetObjectId(SPI_getbinval(SPI_tuptable->vals[i], SPI_tuptable->tupdesc, 1, &isnull));
            int j;
            if (!member_of(login, role) && !member_of(effective, role)) continue;
            for (j = 0; j < 2; j++) {
                Datum d = SPI_getbinval(SPI_tuptable->vals[i], SPI_tuptable->tupdesc, j + 2, &isnull);
                if (!isnull) limits[j] = guard_merge_limit(limits[j], DatumGetInt64(d));
            }
        }
        SPI_finish();
        SetUserIdAndSecContext(saved_user, saved_sec);
        internal = saved_internal;
    } PG_CATCH(); {
        SetUserIdAndSecContext(saved_user, saved_sec);
        internal = saved_internal;
        PG_RE_THROW();
    } PG_END_TRY();
}
static Budget *new_budget(void) {
    MemoryContext ctx = AllocSetContextCreate(TopMemoryContext, "pg_dml_guard statement", ALLOCSET_SMALL_SIZES);
    Budget *b = MemoryContextAllocZero(ctx, sizeof(Budget));
    b->context = ctx;
    b->login = GetSessionUserId();
    b->effective = GetUserId();
    PG_TRY(); { read_limits(b->login, b->effective, b->limits); }
    PG_CATCH(); { MemoryContextDelete(ctx); PG_RE_THROW(); } PG_END_TRY();
    return b;
}
/* Deferred triggers run after ProcessUtility(COMMIT) has returned. Keep a
 * separate budget until the transaction callback, including implicit commits. */
static void save_commit_policy(Budget *source) {
    MemoryContext ctx;
    if (commit_budget && --commit_budget->refs == 0) MemoryContextDelete(commit_budget->context);
    commit_budget = NULL;
    if (!restricted(source)) return;
    ctx = AllocSetContextCreate(TopMemoryContext, "pg_dml_guard deferred", ALLOCSET_SMALL_SIZES);
    commit_budget = MemoryContextAllocZero(ctx, sizeof(Budget));
    commit_budget->context = ctx;
    commit_budget->refs = 1;
    commit_budget->login = source->login;
    commit_budget->effective = source->effective;
    commit_budget->limits[0] = source->limits[0];
    commit_budget->limits[1] = source->limits[1];
}
static void guard_xact(XactEvent event, void *arg) {
    if (event == XACT_EVENT_PRE_COMMIT || event == XACT_EVENT_PRE_PREPARE)
        budget_check(commit_budget);
    if (event == XACT_EVENT_COMMIT || event == XACT_EVENT_ABORT || event == XACT_EVENT_PREPARE) {
        Budget *b = commit_budget;
        commit_budget = NULL;
        if (b && --b->refs == 0) MemoryContextDelete(b->context);
    }
}
static Entry *find_entry(QueryDesc *q) {
    Entry *e;
    for (e = entries; e; e = e->next) if (e->query == q) return e;
    return NULL;
}
static void entry_cleanup(void *arg) {
    Entry *e = arg;
    Entry **p = &entries;
    Budget *b = e->budget;
    while (*p && *p != e) p = &(*p)->next;
    if (*p) *p = e->next;
    if (--b->refs == 0) MemoryContextDelete(b->context);
}
static void check_target(Oid oid, AclMode perms) {
    List *relations;
    ListCell *lc;
    if (!(perms & (ACL_UPDATE | ACL_DELETE))) return;
    relations = find_all_inheritors(oid, AccessShareLock, NULL);
    foreach(lc, relations) {
        if (get_rel_relkind(lfirst_oid(lc)) == RELKIND_FOREIGN_TABLE)
            ereport(ERROR, (errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
                            errmsg("pg_dml_guard: UPDATE/DELETE involving foreign tables is not supported")));
    }
    list_free(relations);
}
static void check_plan(PlannedStmt *p) {
    ListCell *lc;
#if PG_VERSION_NUM >= 160000
    foreach(lc, p->permInfos) {
        RTEPermissionInfo *r = lfirst(lc);
        check_target(r->relid, r->requiredPerms);
    }
#else
    foreach(lc, p->rtable) {
        RangeTblEntry *r = lfirst(lc);
        if (r->rtekind == RTE_RELATION) check_target(r->relid, r->requiredPerms);
    }
#endif
}
static void guard_start(QueryDesc *q, int flags) {
    Budget *b;
    Budget *saved = active_budget;
    bool own;
    Entry *e;
    if (internal || !OidIsValid(rules_oid())) {
        if (prev_start) prev_start(q, flags); else standard_ExecutorStart(q, flags);
        return;
    }
    own = active_budget == NULL || active_budget == procedure_budget;
    if (!active_budget && commit_budget && DatumGetInt32(DirectFunctionCall1(pg_trigger_depth, (Datum)0)) > 0) {
        own = false;
        b = commit_budget;
    } else b = own ? new_budget() : active_budget;
    if (own && !procedure_budget) save_commit_policy(b);
    if (own && procedure_budget) {
        b->limits[0] = guard_merge_limit(b->limits[0], procedure_budget->limits[0]);
        b->limits[1] = guard_merge_limit(b->limits[1], procedure_budget->limits[1]);
    }
    b->refs++; /* also keeps it alive if ExecutorStart raises ERROR */
    active_budget = b;
    PG_TRY(); {
        if (restricted(b) && !(flags & EXEC_FLAG_EXPLAIN_ONLY)) check_plan(q->plannedstmt);
        if (prev_start) prev_start(q, flags); else standard_ExecutorStart(q, flags);
        e = MemoryContextAllocZero(q->estate->es_query_cxt, sizeof(Entry));
        e->query = q; e->budget = b; e->next = entries; entries = e;
        e->cleanup.func = entry_cleanup; e->cleanup.arg = e;
        MemoryContextRegisterResetCallback(q->estate->es_query_cxt, &e->cleanup);
        active_budget = saved;
    } PG_CATCH(); {
        active_budget = saved;
        if (--b->refs == 0) MemoryContextDelete(b->context);
        PG_RE_THROW();
    } PG_END_TRY();
}
#if PG_VERSION_NUM >= 180000
#define RUN_EXTRA
#define RUN_PASS
#else
#define RUN_EXTRA , bool once
#define RUN_PASS , once
#endif
static void guard_run(QueryDesc *q, ScanDirection dir, uint64 count RUN_EXTRA) {
    Entry *e = find_entry(q);
    Entry *saved_entry = active_entry;
    Budget *saved = active_budget;
    if (e) { active_budget = e->budget; active_entry = e; }
    PG_TRY(); {
        budget_check(active_budget);
        if (prev_run) prev_run(q, dir, count RUN_PASS); else standard_ExecutorRun(q, dir, count RUN_PASS);
        budget_check(active_budget);
        active_budget = saved; active_entry = saved_entry;
    } PG_CATCH(); {
        active_budget = saved; active_entry = saved_entry; PG_RE_THROW();
    } PG_END_TRY();
}
static void guard_finish(QueryDesc *q) {
    Entry *e = find_entry(q);
    Entry *saved_entry = active_entry;
    Budget *saved = active_budget;
    if (e) { active_budget = e->budget; active_entry = e; }
    PG_TRY(); {
        if (prev_finish) prev_finish(q); else standard_ExecutorFinish(q);
        budget_check(active_budget);
        active_budget = saved; active_entry = saved_entry;
    } PG_CATCH(); {
        active_budget = saved; active_entry = saved_entry; PG_RE_THROW();
    } PG_END_TRY();
}

/* Utility ABI changed in 13 (QueryCompletion) and 14 (readOnlyTree). */
#if PG_VERSION_NUM >= 140000
#define UTILITY_READONLY bool readOnlyTree,
#define UTILITY_READONLY_PASS readOnlyTree,
#else
#define UTILITY_READONLY
#define UTILITY_READONLY_PASS
#endif
#if PG_VERSION_NUM >= 130000
#define COMPLETION_TYPE QueryCompletion
#else
#define COMPLETION_TYPE char
#endif
static void prepare_attach(Oid oid) {
    Oid saved_user;
    int saved_sec;
    char *command = psprintf("SELECT dml_guard.prepare_attach(%u::regclass)", oid);
    GetUserIdAndSecContext(&saved_user, &saved_sec);
    internal = true;
    SetUserIdAndSecContext(BOOTSTRAP_SUPERUSERID, saved_sec | SECURITY_LOCAL_USERID_CHANGE);
    PG_TRY(); {
        SPI_connect(); SPI_execute(command, false, 0); SPI_finish();
        internal = false;
        SetUserIdAndSecContext(saved_user, saved_sec);
    } PG_CATCH(); {
        internal = false;
        SetUserIdAndSecContext(saved_user, saved_sec);
        PG_RE_THROW();
    } PG_END_TRY();
    pfree(command);
}

static void guard_utility(PlannedStmt *p, const char *sql, UTILITY_READONLY
                          ProcessUtilityContext context, ParamListInfo params,
                          QueryEnvironment *env, DestReceiver *dest, COMPLETION_TYPE *completion) {
    Budget *saved = active_budget;
    Budget *saved_procedure = procedure_budget;
    Budget *volatile temporary = NULL;
    bool installed = !internal && OidIsValid(rules_oid());
    bool budget_utility = !IsA(p->utilityStmt, TransactionStmt);
    if (!budget_utility && !IsAbortedTransactionBlockState()) {
        TransactionStmt *t = (TransactionStmt *)p->utilityStmt;
        budget_utility = t->kind == TRANS_STMT_COMMIT || t->kind == TRANS_STMT_PREPARE;
    }
    if (installed && !active_budget && budget_utility) {
        temporary = new_budget();
        temporary->refs++;
        active_budget = temporary;
        save_commit_policy(temporary);
        if (IsA(p->utilityStmt, CallStmt) || IsA(p->utilityStmt, DoStmt)) procedure_budget = temporary;
    }
    PG_TRY(); {
        if (installed && !internal && !superuser()) {
            Node *n = p->utilityStmt;
            if (IsA(n, CreateTrigStmt) && strncmp(((CreateTrigStmt *)n)->trigname, "pg_dml_guard_", 13) == 0)
                ereport(ERROR, (errcode(ERRCODE_INSUFFICIENT_PRIVILEGE), errmsg("pg_dml_guard: reserved trigger name")));
            if (IsA(n, RenameStmt)) {
                RenameStmt *r = (RenameStmt *)n;
                if (r->renameType == OBJECT_TRIGGER &&
                    (strncmp(r->subname, "pg_dml_guard_", 13) == 0 || strncmp(r->newname, "pg_dml_guard_", 13) == 0))
                    ereport(ERROR, (errcode(ERRCODE_INSUFFICIENT_PRIVILEGE), errmsg("pg_dml_guard: protected triggers cannot be renamed")));
            }
            if (IsA(n, DropStmt) && ((DropStmt *)n)->removeType == OBJECT_TRIGGER) {
                ListCell *lc;
                foreach(lc, ((DropStmt *)n)->objects) {
                    List *names = lfirst(lc);
                    if (strncmp(strVal(llast(names)), "pg_dml_guard_", 13) == 0)
                        ereport(ERROR, (errcode(ERRCODE_INSUFFICIENT_PRIVILEGE), errmsg("pg_dml_guard: protected triggers cannot be dropped")));
                }
            }
            if (IsA(n, AlterTableStmt)) {
                ListCell *lc;
                foreach(lc, ((AlterTableStmt *)n)->cmds) {
                    AlterTableCmd *c = lfirst(lc);
                    if (c->subtype == AT_DisableTrigAll || c->subtype == AT_DisableTrigUser ||
                        ((c->subtype == AT_DisableTrig || c->subtype == AT_EnableReplicaTrig) &&
                         c->name && strncmp(c->name, "pg_dml_guard_", 13) == 0))
                        ereport(ERROR, (errcode(ERRCODE_INSUFFICIENT_PRIVILEGE), errmsg("pg_dml_guard: protected triggers cannot be disabled")));
                }
            }
        }
        if (installed && restricted(active_budget)) {
            if (IsA(p->utilityStmt, TruncateStmt))
                ereport(ERROR, (errcode(ERRCODE_INSUFFICIENT_PRIVILEGE), errmsg("pg_dml_guard: TRUNCATE is forbidden for restricted users")));
            if (IsA(p->utilityStmt, TransactionStmt) && context != PROCESS_UTILITY_TOPLEVEL) {
                TransactionStmt *t = (TransactionStmt *) p->utilityStmt;
                if (t->kind == TRANS_STMT_COMMIT || t->kind == TRANS_STMT_ROLLBACK)
                    ereport(ERROR, (errcode(ERRCODE_INSUFFICIENT_PRIVILEGE), errmsg("pg_dml_guard: transaction control inside a restricted procedure is forbidden")));
            }
        }
        if (installed && !internal && IsA(p->utilityStmt, AlterTableStmt)) {
            ListCell *lc;
            foreach(lc, ((AlterTableStmt *)p->utilityStmt)->cmds) {
                AlterTableCmd *c = lfirst(lc);
                if (c->subtype == AT_AttachPartition) {
                    PartitionCmd *part = (PartitionCmd *)c->def;
                    Oid oid = RangeVarGetRelid(part->name, AccessExclusiveLock, false);
                    prepare_attach(oid);
                }
            }
        }
        /* SPI_commit/SPI_rollback bypass ProcessUtility. Execute restricted
         * CALL/DO atomically so PostgreSQL itself forbids internal commits. */
        if (restricted(active_budget) && (IsA(p->utilityStmt, CallStmt) || IsA(p->utilityStmt, DoStmt)))
            context = PROCESS_UTILITY_QUERY;
        if (prev_utility) prev_utility(p, sql, UTILITY_READONLY_PASS context, params, env, dest, completion);
        else standard_ProcessUtility(p, sql, UTILITY_READONLY_PASS context, params, env, dest, completion);
        budget_check(active_budget);
        active_budget = saved;
        procedure_budget = saved_procedure;
        if (temporary && --temporary->refs == 0) MemoryContextDelete(temporary->context);
    } PG_CATCH(); {
        active_budget = saved;
        procedure_budget = saved_procedure;
        if (temporary && --temporary->refs == 0) MemoryContextDelete(temporary->context);
        PG_RE_THROW();
    } PG_END_TRY();
}
static void check_query(Query *q) {
    ListCell *lc;
    if (q->resultRelation && (q->commandType == CMD_UPDATE || q->commandType == CMD_DELETE
#if PG_VERSION_NUM >= 150000
        || q->commandType == CMD_MERGE
#endif
    )) {
        RangeTblEntry *r = rt_fetch(q->resultRelation, q->rtable);
        if (r->rtekind == RTE_RELATION) check_target(r->relid, ACL_UPDATE | ACL_DELETE);
    }
    foreach(lc, q->cteList) {
        CommonTableExpr *cte = lfirst(lc);
        if (IsA(cte->ctequery, Query)) check_query((Query *)cte->ctequery);
    }
    foreach(lc, q->rtable) {
        RangeTblEntry *r = lfirst(lc);
        if (r->rtekind == RTE_SUBQUERY) check_query(r->subquery);
    }
}
#if PG_VERSION_NUM >= 130000
#define PLANNER_SQL const char *sql,
#define PLANNER_PASS sql,
#else
#define PLANNER_SQL
#define PLANNER_PASS
#endif
#if PG_VERSION_NUM >= 190000
#define PLANNER_EXPLAIN , ExplainState *explain
#define PLANNER_EXPLAIN_PASS , explain
#else
#define PLANNER_EXPLAIN
#define PLANNER_EXPLAIN_PASS
#endif
static PlannedStmt *guard_planner(Query *q, PLANNER_SQL int options, ParamListInfo params PLANNER_EXPLAIN) {
    if (!internal && OidIsValid(rules_oid())) {
        int64 limits[2];
        bool guarded = restricted(active_budget);
        if (!active_budget) {
            read_limits(GetSessionUserId(), GetUserId(), limits);
            guarded = limits[0] >= 0 || limits[1] >= 0;
        }
        if (guarded) check_query(q);
    }
    if (prev_planner) return prev_planner(q, PLANNER_PASS options, params PLANNER_EXPLAIN_PASS);
    return standard_planner(q, PLANNER_PASS options, params PLANNER_EXPLAIN_PASS);
}
/* TimescaleDB rejects ALTER TABLE [ONLY] ... ENABLE TRIGGER on hypertables.
 * Change only our own triggers via the same transactional catalog update and
 * relcache invalidation used by PostgreSQL's EnableDisableTrigger. No arbitrary
 * trigger or catalog access is exposed to SQL callers. */
static bool is_guard_trigger(Form_pg_trigger trigger) {
    Oid ns = get_namespace_oid("dml_guard", true);
    char *function;
    bool own;
    if (!OidIsValid(ns) || get_func_namespace(trigger->tgfoid) != ns) return false;
    if (strcmp(NameStr(trigger->tgname), "pg_dml_guard_mark") != 0 &&
        strcmp(NameStr(trigger->tgname), "pg_dml_guard_update") != 0 &&
        strcmp(NameStr(trigger->tgname), "pg_dml_guard_delete") != 0 &&
        strcmp(NameStr(trigger->tgname), "pg_dml_guard_insert") != 0) return false;
    function = get_func_name(trigger->tgfoid);
    own = function && (strcmp(function, "mark_update") == 0 || strcmp(function, "noop") == 0);
    if (function) pfree(function);
    return own;
}
static HeapTuple guard_trigger_tuple(Oid oid) {
    Relation catalog = table_open(TriggerRelationId, AccessShareLock);
    ScanKeyData key;
    SysScanDesc scan;
    HeapTuple found;
    HeapTuple copy = NULL;
    ScanKeyInit(&key, Anum_pg_trigger_oid, BTEqualStrategyNumber, F_OIDEQ, ObjectIdGetDatum(oid));
    scan = systable_beginscan(catalog, TriggerOidIndexId, true, NULL, 1, &key);
    found = systable_getnext(scan);
    if (HeapTupleIsValid(found)) copy = heap_copytuple(found);
    systable_endscan(scan);
    table_close(catalog, AccessShareLock);
    return copy;
}
static void set_guard_always(Oid oid) {
    HeapTuple tuple = guard_trigger_tuple(oid);
    Form_pg_trigger trigger;
    Relation rel;
    Relation catalog;
    if (!HeapTupleIsValid(tuple)) elog(ERROR, "pg_dml_guard: trigger %u disappeared", oid);
    trigger = (Form_pg_trigger)GETSTRUCT(tuple);
    if (!is_guard_trigger(trigger))
        ereport(ERROR, (errcode(ERRCODE_INSUFFICIENT_PRIVILEGE), errmsg("pg_dml_guard: not a protection trigger")));
    if (trigger->tgenabled != TRIGGER_FIRES_ALWAYS) {
        rel = table_open(trigger->tgrelid, ShareRowExclusiveLock);
        catalog = table_open(TriggerRelationId, RowExclusiveLock);
        trigger->tgenabled = TRIGGER_FIRES_ALWAYS;
        CatalogTupleUpdate(catalog, &tuple->t_self, tuple);
        CacheInvalidateRelcache(rel);
        InvokeObjectPostAlterHook(TriggerRelationId, oid, 0);
        table_close(catalog, RowExclusiveLock);
        table_close(rel, NoLock);
        CommandCounterIncrement();
    }
    heap_freetuple(tuple);
}
static void guard_object_access(ObjectAccessType access, Oid classid, Oid objectid, int subid, void *arg) {
    HeapTuple tuple;
    bool own;
    if (prev_object_access) prev_object_access(access, classid, objectid, subid, arg);
    if (access != OAT_POST_CREATE || classid != TriggerRelationId || !OidIsValid(rules_oid())) return;
    /* Timescale creates chunk triggers through CreateTrigger directly, without
     * ddl_command_end. Make the newly inserted row visible before inspecting it. */
    CommandCounterIncrement();
    tuple = guard_trigger_tuple(objectid);
    if (!HeapTupleIsValid(tuple)) return;
    own = is_guard_trigger((Form_pg_trigger)GETSTRUCT(tuple));
    heap_freetuple(tuple);
    if (own) set_guard_always(objectid);
}
PG_FUNCTION_INFO_V1(guard_ensure_always);
Datum guard_ensure_always(PG_FUNCTION_ARGS) {
    Oid relation = PG_GETARG_OID(0);
    char *name = text_to_cstring(PG_GETARG_TEXT_PP(1));
    if (!superuser())
        ereport(ERROR, (errcode(ERRCODE_INSUFFICIENT_PRIVILEGE), errmsg("pg_dml_guard: only superusers may repair protection triggers")));
    set_guard_always(get_trigger_oid(relation, name, false));
    pfree(name);
    PG_RETURN_VOID();
}
void _PG_init(void) {
    if (!process_shared_preload_libraries_in_progress)
        ereport(ERROR, (errmsg("pg_dml_guard must be loaded via shared_preload_libraries"),
                        errhint("Add pg_dml_guard to shared_preload_libraries and restart PostgreSQL.")));
    preloaded = true;
    prev_object_access = object_access_hook; object_access_hook = guard_object_access;
    RegisterXactCallback(guard_xact, NULL);
    prev_planner = planner_hook; planner_hook = guard_planner;
    prev_start = ExecutorStart_hook; ExecutorStart_hook = guard_start;
    prev_run = ExecutorRun_hook; ExecutorRun_hook = guard_run;
    prev_finish = ExecutorFinish_hook; ExecutorFinish_hook = guard_finish;
    prev_utility = ProcessUtility_hook; ProcessUtility_hook = guard_utility;
}
PG_FUNCTION_INFO_V1(guard_require_preload);
Datum guard_require_preload(PG_FUNCTION_ARGS) {
    if (!preloaded) elog(ERROR, "pg_dml_guard is not preloaded");
    PG_RETURN_VOID();
}
PG_FUNCTION_INFO_V1(guard_marker);
Datum guard_marker(PG_FUNCTION_ARGS) {
    TriggerData *t;
    if (!CALLED_AS_TRIGGER(fcinfo)) elog(ERROR, "must be called as a trigger");
    t = (TriggerData *) fcinfo->context;
    if (!TRIGGER_FIRED_BY_UPDATE(t->tg_event) || !TRIGGER_FIRED_BEFORE(t->tg_event))
        elog(ERROR, "invalid pg_dml_guard marker trigger");
    if (restricted(active_budget) && active_entry) {
        active_entry->marker_rel = RelationGetRelid(t->tg_relation);
        active_entry->marker_tid = t->tg_trigtuple->t_self;
        active_entry->moving = false;
        active_entry->counted = false;
    }
    return PointerGetDatum(t->tg_newtuple);
}
/* A BEFORE trigger may skip an UPDATE and a later MERGE action may DELETE
 * the same row. The marker alone is insufficient: verify PostgreSQL's actual
 * tuple-move flag before treating a physical deletion as an UPDATE. */
static bool moved_partition(Oid oid, ItemPointer tid) {
    Relation rel = table_open(oid, AccessShareLock);
    TupleTableSlot *slot = table_slot_create(rel, NULL);
    bool moved = false;
    if (table_tuple_fetch_row_version(rel, tid, SnapshotAny, slot)) {
        bool free_tuple;
        HeapTuple tuple = ExecFetchSlotHeapTuple(slot, false, &free_tuple);
        moved = HeapTupleHeaderIndicatesMovedPartitions(tuple->t_data);
        if (free_tuple) heap_freetuple(tuple);
    }
    ExecDropSingleTupleTableSlot(slot);
    table_close(rel, AccessShareLock);
    return moved;
}
PG_FUNCTION_INFO_V1(guard_count);
Datum guard_count(PG_FUNCTION_ARGS) {
    int op = PG_GETARG_INT32(0);
    Oid rel = PG_GETARG_OID(1);
    ItemPointer tid = (ItemPointer) PG_GETARG_POINTER(2);
    Entry *e = active_entry;
    Budget *b = active_budget;
    if (op < 0 || op > 2) elog(ERROR, "invalid guard operation");
    if (!restricted(b)) PG_RETURN_BOOL(false);
    if (!e && op == 2) PG_RETURN_BOOL(false); /* COPY INSERT is a utility. */
    if (!e) elog(ERROR, "pg_dml_guard: no active executor");
    if (op == 1 && e->marker_rel == rel && ItemPointerEquals(tid, &e->marker_tid) && !e->counted && moved_partition(rel, tid)) {
        /* A successful physical DELETE during an UPDATE tuple move. The
         * destination INSERT will count it only if insertion succeeds. */
        e->moving = true;
        PG_RETURN_BOOL(false);
    }
    if (op == 2) {
        if (!e->moving || e->counted) PG_RETURN_BOOL(false);
        op = 0;
        e->counted = true;
    } else if (op == 0) {
        if (e->moving && e->counted) PG_RETURN_BOOL(false); /* root's duplicate UPDATE event */
        e->counted = true;
    }
    b->counts[op] = guard_next_count(b->counts[op]);
    if (guard_exceeded(b->counts[op], b->limits[op])) {
        b->exceeded = true;
        if (procedure_budget) procedure_budget->exceeded = true;
        ereport(ERROR, (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
                        errmsg("pg_dml_guard: %s row limit exceeded", op ? "DELETE" : "UPDATE"),
                        errdetail("Limit: " INT64_FORMAT ", rows: " UINT64_FORMAT ", login: %s, effective role: %s.",
                                  b->limits[op], b->counts[op], GetUserNameFromId(b->login, true), GetUserNameFromId(b->effective, true))));
    }
    PG_RETURN_BOOL(false); /* never queue a noop AFTER event */
}
PG_FUNCTION_INFO_V1(guard_noop);
Datum guard_noop(PG_FUNCTION_ARGS) {
    if (!CALLED_AS_TRIGGER(fcinfo)) elog(ERROR, "must be called as a trigger");
    return PointerGetDatum(NULL);
}

PG_FUNCTION_INFO_V1(guard_is_member);
Datum guard_is_member(PG_FUNCTION_ARGS) {
    PG_RETURN_BOOL(member_of(PG_GETARG_OID(0), PG_GETARG_OID(1)));
}

PG_FUNCTION_INFO_V1(guard_ddl);
Datum guard_ddl(PG_FUNCTION_ARGS) {
    bool saved_internal = internal;
    if (!CALLED_AS_EVENT_TRIGGER(fcinfo)) elog(ERROR, "must be called as an event trigger");
    if (internal || !OidIsValid(rules_oid())) PG_RETURN_NULL();
    internal = true;
    PG_TRY(); {
        SPI_connect();
        SPI_execute("SELECT dml_guard.install_triggers()", false, 0);
        SPI_finish();
        internal = saved_internal;
    } PG_CATCH(); { internal = saved_internal; PG_RE_THROW(); } PG_END_TRY();
    PG_RETURN_NULL();
}
