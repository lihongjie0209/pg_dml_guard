# Repository workflow

- 除非用户另行要求，后续开发与修复均在 `v0.1.x` 分支进行。该分支也是 GitHub 默认分支。
- Git 分支名称保持小写。
- 补丁发布使用 `0.1.N` 格式的注释标签（例如 `0.1.0`），不添加 `v` 前缀。
- 发布前保持 Cargo.toml、pg_dml_guard.control、版本化 SQL 与 docs/releases 中的发布说明版本一致，并等待 CI 通过。
- 禁止移动或覆盖已发布的版本标签。通过新的补丁版本发布修复。
- GitHub Actions 自动测试、打包和发布；不要绕过失败的测试发布二进制。
