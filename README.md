# B4 Harbor 任务环境：支付清结算·性能与容量工程（#17908）

本仓库交付 Harbor v1.0 标准超长程工程任务环境 **`b4-harbor-payment-capacity-p17908`**（复合覆盖索引与单事务多值批量入账消除 N+1、增量物化预聚合 `settlement_rollups` 与复式分币守恒对账、`VirtualClock` 分级令牌桶准入控制、16 线程并发容量压测探针与 SQL 预算遥测）。

## 目录结构
- `task.toml` / `instruction.md`：Harbor v1.0 任务配置与详细任务规格说明
- `environment/`：`environment/Dockerfile`（构建期将 `app` 与 `tests_baseline` 烘入 `/workspace`）、`environment/requirements.txt`、四模块待优化初始工程 `environment/app/` 与 12 项历史基线回归 `environment/tests_baseline/test_payment_baseline.py`
- `solution/`：`solution/solve.sh` 与 `solution/patch_files/app/` 完整参考解
- `tests/`：`tests/test.sh`（严格输出 `/logs/verifier/reward.txt` 为 `1` 或 `0`）与 36 项黑盒判分测试 `tests/test_outputs.py`
- `milestones/`：`milestones/MILESTONES.md`、`milestones/dag.json`、`milestones/telemetry_log.json` 与 `milestones/checkpoints/check_m1.py`、`milestones/checkpoints/check_m2.py`、`milestones/checkpoints/check_m3.py`、`milestones/checkpoints/check_m4.py`
- `verification/`：`verification/verify_all.sh`、`verification/run_mutation_test.py`（18 项变异体 100% 检出）、`verification/mutation_report.json`、`verification/MUTATION_SUMMARY.md`、实测日志与 `verification/sha256sums.txt`
- `audit/`：`audit/model_trial_trace.json` 与 `audit/anti_cheat_audit.md`
- `LICENSE_MANIFEST.md` / `third_party_licenses.json`：原创声明、AI 训练与改写授权及依赖许可证清单

## 一键复现验证
```bash
PYTHON_BIN=/Users/peixiaokong/.gemini/antigravity/scratch/.venv-adobs/bin/python bash verification/verify_all.sh
```
