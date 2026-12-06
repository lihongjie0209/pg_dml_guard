//! Allocation-free budget policy, independent of PostgreSQL's error machinery.
#![deny(missing_docs)]

/// Merge two limits; a negative value means unlimited.
#[no_mangle]
pub extern "C" fn guard_merge_limit(current: i64, candidate: i64) -> i64 {
    std::panic::catch_unwind(|| match (current >= 0, candidate >= 0) {
        (true, true) => current.min(candidate),
        (true, false) => current,
        (false, _) => candidate,
    })
    .unwrap_or(0)
}

/// Saturating increment prevents counter wraparound from reopening a budget.
#[no_mangle]
pub extern "C" fn guard_next_count(count: u64) -> u64 {
    std::panic::catch_unwind(|| count.saturating_add(1)).unwrap_or(u64::MAX)
}

/// Whether a completed row modification exceeds its limit.
#[no_mangle]
pub extern "C" fn guard_exceeded(count: u64, limit: i64) -> bool {
    std::panic::catch_unwind(|| limit >= 0 && count > limit as u64).unwrap_or(true)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn allows_exact_limit() {
        assert!(!guard_exceeded(100, 100));
    }
    #[test]
    fn rejects_first_excess_row() {
        assert!(guard_exceeded(101, 100));
    }
    #[test]
    fn zero_forbids_first_row() {
        assert!(guard_exceeded(1, 0));
    }
    #[test]
    fn unlimited_allows_maximum_counter() {
        assert!(!guard_exceeded(u64::MAX, -1));
    }
    #[test]
    fn chooses_strictest_matching_rule() {
        assert_eq!(guard_merge_limit(100, 20), 20);
    }
    #[test]
    fn unlimited_never_relaxes_existing_rule() {
        assert_eq!(guard_merge_limit(20, -1), 20);
    }
    #[test]
    fn first_rule_replaces_unlimited() {
        assert_eq!(guard_merge_limit(-1, 20), 20);
    }
    #[test]
    fn increment_saturates() {
        assert_eq!(guard_next_count(u64::MAX), u64::MAX);
    }
}
