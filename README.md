# Doris 空分区优化工具 — Web 版

一个 Web 界面工具，用于扫描 Apache Doris 集群中 RANGE（及可选 LIST）分区表的空分区，通过临时分区替换降低 tablet 数量，同时自动生成审计恢复文件。

## 快速开始

```bash
cd doris_web_optimizer

# 安装依赖（首次）
pip3 install flask pymysql

# 启动服务
python3 app.py

# 浏览器打开
open http://127.0.0.1:5800
```

## 操作流程

### ① 连接 Doris

左侧面板填写连接信息：

| 字段 | 说明 | 默认值 |
|------|------|--------|
| Host | Doris FE 地址 | 127.0.0.1 |
| Port | MySQL 协议端口 | 9030 |
| User | 用户名 | root |
| Password | 密码 | 空 |

### ② 选择库表 + 设定参数

- 点击数据库名展开表列表，手动勾选
- **全选 / 取消全选** 快捷操作
- ⟳ 刷新按钮：库级和全局
- **过期阈值**：分区结束日期在此天数之前
- **扫描范围**：默认 **仅 RANGE 分区表**，可切换为所有分区表

### ③ 扫描 & 验证

点击 **🔍 扫描空分区**，完成后显示：
- 总体统计卡片 + **按库/表分组统计表**（支持复选框联动筛选）
- 详细分区列表，复选框可逐行勾选
- **分区类型**：RANGE / LIST / colocate（红色，不可优化）
- **分桶**：已最优（绿色 1 ✓）/ 待优化 / colocate（红色禁用）
- 非日期键 RANGE 分区（INT/BIGINT 等）保留不跳过

点击 **🧪 验证选中**，SSE 流式逐行更新 COUNT 结果。

### ④ 执行 & 审计

点击 **⚡ 执行优化**，逐分区 **ADD TEMPORARY PARTITION (BUCKETS=1) → REPLACE PARTITION**，SSE 流式显示结果。执行前二次确认。

> Doris 的 REPLACE PARTITION 会将临时分区与正式分区交换，原分区由 Doris 自动删除。如果 ADD TEMPORARY PARTITION 失败，原分区完全不受影响；如果 REPLACE 失败，临时分区自动清理，原分区同样不受影响。相比 DROP → ADD 方案零风险。

每次执行自动生成审计目录 `doris_partition_optimize/audit_YYYYMMDD_HHMMSS/`：

- **`recovery.sql`**：用原始分桶数重建分区的完整 SQL，含注释标注分桶数和分区信息
- **`exec.log`**：逐分区 TEMP_ADD / REPLACE SQL 和执行结果
- **`partition_info.log`**：原始 SHOW PARTITIONS 元数据（Table / PartitionName / PartitionKey / Buckets / Range 等），Tab 分隔

### ⑤ 暂停 / 终止 / 恢复

操作过程中出现红色 **⏹ 终止** 按钮：

| 操作 | 终止后状态 | 恢复方式 |
|------|-----------|---------|
| 扫描 | 结果丢弃 | 重新点击扫描 |
| 验证 | 已完成的结果保留 | 再次点击「验证选中」，自动跳过已验证分区 |
| 执行 | 已完成的 TEMP_ADD+REPLACE 保留 | 再次点击「执行优化」，弹窗显示进度，仅处理未完成分区 |

## 分区类型支持

| 类型 | 过滤逻辑 |
|------|----------|
| RANGE 日期键 | 按 Range 结束值 + 截止日过滤 |
| RANGE 非日期键 (INT/BIGINT) | 保留，不过滤日期 |
| RANGE 类型最小值起始键 | 识别为 LESS THAN，不使用双点区间 |
| RANDOM 分布 | `DISTRIBUTED BY RANDOM` 语法 |
| Colocate 表 | 自动标记禁用，不可修改分桶数 |
| 动态分区表 | 从 CREATE TABLE 提取建表分布键（非 SHOW PARTITIONS 的） |
| LIST 单键 / 复合键 | 手动切换扫描范围启用 |
| LIST NULL 值 | 不加引号输出 `VALUES IN (NULL)` |

## 安全机制

1. 扫描仅读元数据，不操作数据
2. 执行前逐分区 COUNT(\*) 验证
3. COUNT ≠ 0 的分区自动取消勾选
4. 执行前二次确认弹窗
5. BUCKETS=1 和 colocate 分区复选框禁用
6. 动态分区自动关 → 操作 → 恢复
7. **临时分区替换**：ADD TEMPORARY PARTITION 失败 → 原分区零影响；REPLACE 失败 → 自动清理临时分区，原分区不变
8. 审计文件完整记录 TEMP_ADD / REPLACE SQL，万一失败可用 `recovery.sql` 恢复

## 技术架构

- **后端**：Python Flask + PyMySQL
- **前端**：原生 HTML/CSS/JS 单页应用
- **实时反馈**：Server-Sent Events (SSE) 流式推送验证/执行进度，支持 AbortController 终止

## 命令行脚本

同目录下另有 Shell 版本：

```bash
./doris_optimize_empty_partitions_v2.sh              # 审计模式
./doris_optimize_empty_partitions_v2.sh --execute    # 执行模式
```
