#!/usr/bin/env python3
"""
Doris 空分区优化工具 — Web 版
Flask + PyMySQL 后端
"""

import os
import re
import json
import pymysql
from datetime import datetime, timedelta
from collections import OrderedDict
from flask import Flask, request, jsonify, session, render_template, Response, stream_with_context

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "doris-web-optimizer-dev-key")

# ──────────────────────────── 常量 ────────────────────────────

SKIP_DBS = re.compile(r"^(information_schema|mysql|__internal_schema|_statistics_)$")

NUMERIC_KEY_TYPES = {
    "TINYINT", "SMALLINT", "INT", "BIGINT", "LARGEINT",
    "BOOLEAN", "DECIMAL", "DECIMALV2", "DECIMAL32", "DECIMAL64", "DECIMAL128",
    "FLOAT", "DOUBLE",
}

RE_DOUBLE_DOT = re.compile(r"\.\.types\s*:\s*\[([^\]]*)\]\s*;\s*keys\s*:\s*\[([^\]]*)\]")
RE_RANGE_START = re.compile(r"^\[types\s*:\s*\[([^\]]*)\]\s*;\s*keys\s*:\s*\[([^\]]*)\]")
RE_DYN_PARTITION = re.compile(r'"dynamic_partition\.enable"\s*=\s*"true"', re.IGNORECASE)


# ──────────────────────────── 工具函数 ────────────────────────────

def _get_conn():
    cfg = session.get("db_config")
    if not cfg:
        raise RuntimeError("未配置数据库连接")
    return pymysql.connect(
        host=cfg["host"],
        port=cfg["port"],
        user=cfg["user"],
        password=cfg.get("password", ""),
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=20,
        read_timeout=300,
    )


def _query(sql, db=None):
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            if db:
                cur.execute("USE `%s`" % db)
            cur.execute(sql)
            return cur.fetchall()
    finally:
        conn.close()


def _execute(sql, db=None):
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            if db:
                cur.execute("USE `%s`" % db)
            cur.execute(sql)
            conn.commit()
            return cur.rowcount
    finally:
        conn.close()


def _parse_range(prange):
    """解析 Range 字段，返回 end_key / start_key / key_types / has_double_dot"""
    result = {"end_key": None, "start_key": None, "key_types": None, "has_double_dot": False}

    m = RE_DOUBLE_DOT.search(prange)
    if m:
        result["key_types"] = m.group(1).strip()
        result["end_key"] = m.group(2).strip()
        result["has_double_dot"] = True
        sm = RE_RANGE_START.match(prange)
        if sm:
            result["start_key"] = sm.group(2).strip()
        return result

    m = RE_RANGE_START.match(prange)
    if m:
        result["key_types"] = m.group(1).strip()
        result["end_key"] = m.group(2).strip()
        return result

    return result


def _parse_list_values(prange, pkey_info):
    """从 LIST 分区的 Range 字段提取 VALUES IN 子句的内容

    支持两种格式:
      方括号格式:
        [types: [DATEV2, VARCHAR]; keys: [2024-01-01, Beijing]; , types: [...]; keys: [...]; ]
      圆括号格式:
        (("Beijing"), ("Shanghai"), ("Hong Kong"))
    """
    prange = prange.strip()
    if not prange:
        return prange

    is_composite = "," in pkey_info

    # ---------- 格式 1: 方括号 types/keys ----------
    if prange.startswith("["):
        inner = prange[1:-1].strip() if prange.endswith("]") else prange[1:].strip()
        segments = re.split(r";\s*,\s*", inner)
        keys_list = []
        types_first = ""
        for seg in segments:
            seg = seg.strip().rstrip(";").strip()
            m = re.match(r"types\s*:\s*\[([^\]]*)\]\s*;\s*keys\s*:\s*\[([^\]]*)\]", seg)
            if m:
                if not types_first:
                    types_first = m.group(1).strip()
                keys_list.append(m.group(2).strip())

        if not keys_list:
            return prange

        if not is_composite:
            ktype = types_first.upper() if types_first else ""
            values = []
            for k in keys_list:
                v = k.strip()
                if v.upper() == "NULL":
                    values.append("NULL")
                elif ktype in NUMERIC_KEY_TYPES:
                    values.append(v)
                else:
                    values.append('"' + v.strip('"').strip("'") + '"')
            return ", ".join(values)
        else:
            ktypes = [t.strip().upper() for t in types_first.split(",")] if types_first else []
            tuples = []
            for k in keys_list:
                vals = [v.strip() for v in k.split(",")]
                parts = []
                for i, v in enumerate(vals):
                    t = ktypes[i] if i < len(ktypes) else ""
                    if v.upper() == "NULL":
                        parts.append("NULL")
                    elif t in NUMERIC_KEY_TYPES:
                        parts.append(v)
                    else:
                        parts.append('"' + v.strip('"').strip("'") + '"')
                tuples.append("(" + ", ".join(parts) + ")")
            return ", ".join(tuples)

    # ---------- 格式 2: 圆括号（兼容旧版） ----------
    if prange.startswith("("):
        prange = prange[1:]
    if prange.endswith(")"):
        prange = prange[:-1]
    prange = prange.strip()
    if not prange:
        return prange

    if not is_composite:
        parts = re.findall(
            r"\(\s*((?:\"[^\"]*\"|\'[^\']*\'|[^,()]+(?:\s*,\s*[^,()]+)*))\s*\)",
            prange)
        if parts:
            values = [p.strip().strip('"').strip("'") for p in parts]
            return ", ".join('"' + v + '"' for v in values)
        parts = re.findall(r'(?:\"([^\"]*)\"|\'([^\']*)\'|([^,]+))', prange)
        values = [a or b or c for a, b, c in parts]
        values = [v.strip() for v in values if v.strip()]
        return ", ".join('"' + v + '"' for v in values) if values else ""
    else:
        return prange


def _extract_date(key_str):
    """从分区键值提取 date 对象，处理复合键和 YYYYMMDD 格式"""
    first = key_str.split(",")[0].strip().strip('"').strip("'")
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", first)
    if m:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", first)
    if m:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
    return None


def _format_values(key_str, key_types_str):
    """根据类型格式化分区值: 数值型不加引号"""
    values = [v.strip().strip('"').strip("'") for v in key_str.split(",")]
    types = [t.strip() for t in key_types_str.split(",")] if key_types_str else []
    parts = []
    for i, v in enumerate(values):
        t = types[i].upper() if i < len(types) else ""
        parts.append(v if t in NUMERIC_KEY_TYPES else '"%s"' % v)
    return ", ".join(parts)


def _is_type_min(key_str, key_type):
    """判断分区起始值是否为对应数据类型的最小值（说明原分区是 LESS THAN 而非双点区间）"""
    if not key_str or not key_type:
        return False
    t = key_type.strip().upper()
    v = key_str.strip()
    type_mins = {
        'TINYINT': '-128', 'SMALLINT': '-32768', 'INT': '-2147483648',
        'BIGINT': '-9223372036854775808',
        'LARGEINT': '-170141183460469231731687303715884105728',
    }
    return t in type_mins and v == type_mins[t]


def _format_dist_key(dist_key):
    """格式化分布键：普通列加反引号，RANDOM 不加"""
    dk = dist_key.strip().upper()
    if dk == "RANDOM":
        return "RANDOM"
    parts = ["`%s`" % k.strip() for k in dist_key.split(",") if k.strip()]
    return ", ".join(parts)


# ──────────────────────────── API: 连接 ────────────────────────────

@app.route("/api/connect", methods=["POST"])
def api_connect():
    data = request.get_json(force=True)
    host = data.get("host", "127.0.0.1")
    port = int(data.get("port", 9030))
    user = data.get("user", "root")
    password = data.get("password", "")
    try:
        conn = pymysql.connect(
            host=host, port=port, user=user, password=password,
            charset="utf8mb4", connect_timeout=20,
        )
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
        conn.close()
    except Exception as e:
        return jsonify({"ok": False, "error": "连接失败: %s" % e}), 200
    session["db_config"] = {"host": host, "port": port, "user": user, "password": password}
    return jsonify({"ok": True, "host": host, "port": port, "user": user})


@app.route("/api/disconnect", methods=["POST"])
def api_disconnect():
    session.pop("db_config", None)
    session.pop("scan_cache", None)
    return jsonify({"ok": True})


# ──────────────────────────── API: 库 / 表 ────────────────────────────

@app.route("/api/databases", methods=["GET"])
def api_databases():
    try:
        rows = _query("SHOW DATABASES")
        dbs = sorted([list(r.values())[0] for r in rows if not SKIP_DBS.match(list(r.values())[0])])
        return jsonify({"ok": True, "databases": dbs})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 200


@app.route("/api/tables/<db>", methods=["GET"])
def api_tables(db):
    try:
        rows = _query(
            "SELECT TABLE_NAME FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = '%s' AND TABLE_TYPE = 'BASE TABLE'" % db, db=db)
        tables = sorted([list(r.values())[0] for r in rows])
        return jsonify({"ok": True, "database": db, "tables": tables})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 200


# ──────────────────────────── API: 扫描 ────────────────────────────


# ──────────────────────────── 审计文件 ────────────────────────────

def _generate_recovery_sql(part):
    """生成恢复 SQL：用原分桶数重建分区的 ADD PARTITION 语句"""
    db = part["db"]
    tbl = part["table"]
    pname = part["partition_name"]
    dist_key = _format_dist_key(part.get("dist_key", ""))
    orig_buckets = part.get("buckets", "?")
    ptype = part.get("partition_type", "RANGE")
    comment = "-- 恢复分区: %s.%s.%s (原分桶数: %s)\n" % (db, tbl, pname, orig_buckets)

    dist_clause = "DISTRIBUTED BY RANDOM" if dist_key == "RANDOM" else "DISTRIBUTED BY HASH(%s)" % dist_key
    if ptype == "LIST":
        list_vals = part.get("list_values", "")
        return comment + (
            "ALTER TABLE `%s`.`%s` ADD PARTITION `%s` "
            "VALUES IN (%s) "
            + dist_clause + " BUCKETS %s;"
        ) % (db, tbl, pname, list_vals, orig_buckets)
    else:
        start_key = part.get("start_key", "")
        end_key = part.get("end_key", "")
        has_dd = part.get("has_double_dot", False)
        key_types = part.get("key_types", "")
        first_kt = key_types.split(",")[0].strip() if key_types else ""
        if start_key and has_dd and not _is_type_min(start_key, first_kt):
            fmt_start = _format_values(start_key, key_types)
            fmt_end = _format_values(end_key, key_types)
            return comment + (
                "ALTER TABLE `%s`.`%s` ADD PARTITION `%s` "
                "VALUES [(%s), (%s)) "
                + dist_clause + " BUCKETS %s;"
            ) % (db, tbl, pname, fmt_start, fmt_end, orig_buckets)
        else:
            fmt_end = _format_values(end_key, key_types)
            return comment + (
                "ALTER TABLE `%s`.`%s` ADD PARTITION `%s` "
                "VALUES LESS THAN (%s) "
                + dist_clause + " BUCKETS %s;"
            ) % (db, tbl, pname, fmt_end, orig_buckets)


def _write_audit(audit_dir, db, tbl, pname, recovery_sql, drop_sql, add_sql, ok, error="", part=None):
    """写入审计文件：恢复 SQL + 执行日志"""
    recovery_file = os.path.join(audit_dir, "recovery.sql")
    exec_log = os.path.join(audit_dir, "exec.log")
    info_file = os.path.join(audit_dir, "partition_info.log")
    # 首次写入表头
    if not os.path.exists(info_file):
        with open(info_file, "w") as f:
            f.write("# Table\tPartitionName\tPartitionKey\tPartitionType\tBuckets\tDataSize\tDistributionKey\tRange\n")
    # 写入分区元数据
    if part:
        with open(info_file, "a") as f:
            f.write("%s.%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n" % (
                db, tbl,
                pname,
                part.get("partition_key", ""),
                part.get("partition_type", ""),
                part.get("buckets", "?"),
                part.get("data_size", ""),
                part.get("dist_key", ""),
                part.get("range_str", "").replace("\t", " "),
            ))
    with open(recovery_file, "a") as f:
        f.write(recovery_sql + "\n")
    with open(exec_log, "a") as f:
        status = "OK  " if ok else "FAIL"
        f.write("[%s] %s.%s.%s\n" % (status, db, tbl, pname))
        f.write("  TEMP_ADD: %s\n" % drop_sql)
        f.write("  REPLACE:  %s\n" % add_sql)
        if error:
            f.write("  ERROR: %s\n" % error)
        f.write("\n")


@app.route("/api/scan", methods=["POST"])
def api_scan():
    """扫描空分区"""
    data = request.get_json(force=True)
    selections = data.get("selections", [])
    cutoff_days = int(data.get("cutoff_days", 7))
    partition_types = data.get("partition_types", "all")  # "all" 或 "range"

    cutoff_date = datetime.now().date() - timedelta(days=cutoff_days)

    results = []
    audit_dir = os.path.join(
        os.environ.get("OUTPUT_DIR", "./doris_partition_optimize"),
        "audit_" + datetime.now().strftime("%Y%m%d_%H%M%S"))
    os.makedirs(audit_dir, exist_ok=True)
    errors = []

    for sel in selections:
        db = sel.get("db", "")
        tables = sel.get("tables", [])
        if not tables:
            try:
                # 仅取 BASE TABLE，跳过视图、物化视图、外表
                all_rows = _query(
                    "SELECT TABLE_NAME FROM information_schema.tables "
                    "WHERE TABLE_SCHEMA = '%s' AND TABLE_TYPE = 'BASE TABLE'" % db, db=db)
                tables = sorted([list(r.values())[0] for r in all_rows])
            except Exception as e:
                errors.append("%s: 获取表列表失败 - %s" % (db, e))
                continue

        for tbl in tables:
            try:
                create_rows = _query("SHOW CREATE TABLE `%s`" % tbl, db=db)
                if not create_rows:
                    continue
                create_sql = list(create_rows[0].values())[1] or ""
                # 同时支持 RANGE 和 LIST 分区
                is_range = "PARTITION BY RANGE" in create_sql.upper()
                is_list = "PARTITION BY LIST" in create_sql.upper()
                if not is_range and not is_list:
                    continue
                partition_type = "LIST" if is_list else "RANGE"
                # 分区类型过滤：仅扫描 RANGE 时跳过 LIST 表
                if partition_types == "range" and partition_type == "LIST":
                    continue
                # colocate 表检测：分桶数不可改，标记为 colocate
                is_colocate = '"colocate_with"' in create_sql
                dyn_partition = bool(RE_DYN_PARTITION.search(create_sql.replace("\n", " ")))
                # 动态分区表：从 CREATE TABLE 中提取真正的分布键（SHOW PARTITIONS 的可能不一致）
                dyn_dist_key = ""
                if dyn_partition:
                    dist_match = re.search(r'DISTRIBUTED BY HASH\s*\(([^)]+)\)', create_sql, re.IGNORECASE)
                    if dist_match:
                        dyn_dist_key = dist_match.group(1).strip().strip('`')

                # 设置查询超时为 10 分钟，避免多分区表超时
                try:
                    _query("SET SESSION query_timeout = 600", db=db)
                except:
                    pass
                part_rows = _query("SHOW PARTITIONS FROM `%s`" % tbl, db=db)
                if not part_rows:
                    continue

                for row in part_rows:
                    pname = row.get("PartitionName", "")
                    data_size = str(row.get("DataSize", "")).strip().replace(",", "")
                    prange = row.get("Range", "")
                    dist_key = row.get("DistributionKey", "")
                    if dyn_dist_key:
                        dist_key = dyn_dist_key
                    pkey_info = row.get("PartitionKey", "")
                    buckets = str(row.get("Buckets", "")).strip()

                    try:
                        if float(data_size) != 0:
                            continue
                    except ValueError:
                        continue

                    if partition_type == "RANGE":
                        parsed = _parse_range(prange)
                        end_key = parsed["end_key"]
                        if not end_key or "maxvalue" in end_key.lower():
                            continue

                        end_date = _extract_date(end_key)
                        if end_date is not None and end_date >= cutoff_date:
                            continue

                        results.append({
                            "db": db, "table": tbl, "partition_name": pname,
                            "partition_type": "RANGE",
                            "range_str": prange,
                            "start_key": parsed.get("start_key", ""),
                            "end_key": end_key,
                            "end_date": (end_date.isoformat() if end_date else ""),
                            "has_double_dot": parsed.get("has_double_dot", False),
                            "data_size": data_size,
                            "dist_key": dist_key,
                            "partition_key": pkey_info,
                            "key_types": parsed.get("key_types", ""),
                            "list_values": "",
                            "dynamic_partition": dyn_partition,
                            "buckets": buckets,
                            "already_optimized": buckets == "1",
                            "colocate": is_colocate,
                            "count_verified": False,
                            "count_result": None,
                        })
                    else:
                        # LIST 分区
                        list_values = _parse_list_values(prange, pkey_info)
                        if not list_values:
                            continue

                        # 日期过滤：遍历分区键所有列，对日期类型列做截止日判断
                        _date_types = {'DATE', 'DATEV2', 'DATETIME', 'DATETIMEV2'}
                        _type_match = re.search(r'types\s*:\s*\[([^\]]*)\]', prange)
                        if _type_match:
                            _key_types = [t.strip().upper() for t in _type_match.group(1).strip().split(',')]
                            _date_indices = [i for i, t in enumerate(_key_types) if t in _date_types]
                            if _date_indices:
                                _key_matches = re.findall(r'keys\s*:\s*\[([^\]]*)\]', prange)
                                _all_after = True
                                for _km in _key_matches:
                                    _vals = [v.strip().strip('"').strip("'") for v in _km.strip().split(',')]
                                    for _idx in _date_indices:
                                        if _idx < len(_vals):
                                            _dt = _extract_date(_vals[_idx])
                                            if _dt and _dt < cutoff_date:
                                                _all_after = False
                                                break
                                    if not _all_after:
                                        break
                                if _all_after:
                                    continue

                        results.append({
                            "db": db, "table": tbl, "partition_name": pname,
                            "partition_type": "LIST",
                            "range_str": prange,
                            "start_key": "",
                            "end_key": "",
                            "end_date": "",
                            "has_double_dot": False,
                            "data_size": data_size,
                            "dist_key": dist_key,
                            "partition_key": pkey_info,
                            "key_types": "",
                            "list_values": list_values,
                            "dynamic_partition": dyn_partition,
                            "buckets": buckets,
                            "already_optimized": buckets == "1",
                            "colocate": is_colocate,
                            "count_verified": False,
                            "count_result": None,
                        })
            except Exception as e:
                # 静默跳过物化视图、视图、外表等非内部表
                err_msg = str(e).lower()
                if any(kw in err_msg for kw in ('materialized view', 'not support', 'view', 'external')):
                    continue
                errors.append("%s.%s: %s" % (db, tbl, e))
                continue

    session["scan_cache"] = results
    session["cutoff_date"] = cutoff_date.isoformat()

    return jsonify({
        "ok": True,
        "cutoff_date": cutoff_date.isoformat(),
        "cutoff_days": cutoff_days,
        "total_candidates": len(results),
        "candidates": results,
        "errors": errors,
    })


# ──────────────────────────── API: 验证 ────────────────────────────

@app.route("/api/verify", methods=["POST"])
def api_verify():
    data = request.get_json(force=True)
    partitions = data.get("partitions", [])

    results = []
    audit_dir = os.path.join(
        os.environ.get("OUTPUT_DIR", "./doris_partition_optimize"),
        "audit_" + datetime.now().strftime("%Y%m%d_%H%M%S"))
    os.makedirs(audit_dir, exist_ok=True)
    for p in partitions:
        db, tbl, pname = p["db"], p["table"], p["partition_name"]
        try:
            rows = _query(
                "SELECT COUNT(*) AS cnt FROM `%s` PARTITION (`%s`)" % (tbl, pname), db=db)
            cnt = rows[0]["cnt"] if rows else -1
            results.append({
                "db": db, "table": tbl, "partition_name": pname,
                "count": cnt, "is_empty": cnt == 0, "error": None,
            })
        except Exception as e:
            results.append({
                "db": db, "table": tbl, "partition_name": pname,
                "count": None, "is_empty": False, "error": str(e),
            })

    cache = session.get("scan_cache", [])
    verify_map = {(r["db"], r["table"], r["partition_name"]): r for r in results}
    for c in cache:
        key = (c["db"], c["table"], c["partition_name"])
        if key in verify_map:
            vr = verify_map[key]
            c["count_verified"] = True
            c["count_result"] = vr["count"]
    session["scan_cache"] = cache

    empty_count = sum(1 for r in results if r["is_empty"])
    data_count = sum(1 for r in results if not r["is_empty"] and r["error"] is None)
    error_count = sum(1 for r in results if r["error"])

    return jsonify({
        "ok": True, "total": len(results),
        "empty_count": empty_count, "data_count": data_count, "error_count": error_count,
        "results": results,
    })


# ──────────────────────────── API: 执行 ────────────────────────────


# ──────────────────────────── API: 验证（流式） ────────────────────────────

@app.route("/api/verify-stream", methods=["POST"])
def api_verify_stream():
    """SSE 流式：逐分区 COUNT(*) 验证，每完成一个即刻推送结果"""
    data = request.get_json(force=True)
    partitions = data.get("partitions", [])

    def generate():
        empty_count = 0
        data_count = 0
        error_count = 0
        for i, p in enumerate(partitions):
            db, tbl, pname = p["db"], p["table"], p["partition_name"]
            try:
                rows = _query(
                    "SELECT COUNT(*) AS cnt FROM `%s` PARTITION (`%s`)" % (tbl, pname), db=db)
                cnt = rows[0]["cnt"] if rows else -1
                is_empty = (cnt == 0)
                if is_empty:
                    empty_count += 1
                else:
                    data_count += 1
                result = {"db": db, "table": tbl, "partition_name": pname,
                          "count": cnt, "is_empty": is_empty, "error": None,
                          "progress": i + 1, "total": len(partitions)}
            except Exception as e:
                error_count += 1
                result = {"db": db, "table": tbl, "partition_name": pname,
                          "count": None, "is_empty": False, "error": str(e),
                          "progress": i + 1, "total": len(partitions)}
            yield "data: %s\n\n" % json.dumps(result)

        # 最终汇总
        summary = {"status": "done", "empty_count": empty_count,
                   "data_count": data_count, "error_count": error_count,
                   "total": len(partitions)}
        yield "data: %s\n\n" % json.dumps(summary)

    return Response(stream_with_context(generate()), mimetype="text/event-stream")


# ──────────────────────────── API: 执行（流式） ────────────────────────────

@app.route("/api/execute-stream", methods=["POST"])
def api_execute_stream():
    """SSE 流式：逐分区 DROP + ADD，每完成一个即刻推送结果"""
    data = request.get_json(force=True)
    partitions = data.get("partitions", [])

    cache = session.get("scan_cache", [])
    cache_map = {(c["db"], c["table"], c["partition_name"]): c for c in cache}
    full_partitions = []
    for p in partitions:
        key = (p["db"], p["table"], p["partition_name"])
        full_partitions.append(cache_map.get(key, p))

    groups = OrderedDict()
    for p in full_partitions:
        gk = (p["db"], p["table"])
        groups.setdefault(gk, []).append(p)

    success = 0
    fail = 0

    def generate():
        nonlocal success, fail
        audit_dir = os.path.join(
            os.environ.get("OUTPUT_DIR", "./doris_partition_optimize"),
            "audit_" + datetime.now().strftime("%Y%m%d_%H%M%S"))
        os.makedirs(audit_dir, exist_ok=True)
        for (db, tbl), parts in groups.items():
            dyn_partition = parts[0].get("dynamic_partition", False)
            raw_dk = parts[0].get("dist_key", "")
            # 动态分区表：可能缓存了旧的 SHOW PARTITIONS 分布键，用前端传来的正确值
            dist_key = _format_dist_key(raw_dk)
            key_types = parts[0].get("key_types", "")

            if dyn_partition:
                try:
                    _execute(
                        'ALTER TABLE `%s` SET ("dynamic_partition.enable" = "false")' % tbl, db=db)
                except Exception as e:
                    yield "data: %s\n\n" % json.dumps({
                        "db": db, "table": tbl, "step": "disable_dyn",
                        "ok": False, "error": "关闭动态分区失败: %s" % e,
                    })
                    fail += 1
                    continue

            for part in parts:
                pname = part["partition_name"]
                start_key_raw = part.get("start_key", "")
                end_key_raw = part.get("end_key", "")
                has_dd = part.get("has_double_dot", False)
                kt = part.get("key_types", key_types)

                # STEP 1: 生成临时分区名 + ADD TEMPORARY PARTITION
                temp_name = "ot_" + pname
                if len(temp_name) > 50:
                    temp_name = "ot_" + pname[:46]

                # 清理可能的残留临时分区（上次失败遗留）
                try:
                    _execute("ALTER TABLE `%s` DROP TEMPORARY PARTITION `%s`" % (tbl, temp_name), db=db)
                except:
                    pass

                drop_sql = ""  # placeholder
                partition_type = part.get("partition_type", "RANGE")
                if partition_type == "LIST":
                    list_vals = part.get("list_values", "")
                    dc = "DISTRIBUTED BY RANDOM" if dist_key == "RANDOM" else "DISTRIBUTED BY HASH(%s)" % dist_key
                    sql_add = (
                        "ALTER TABLE `%s` ADD TEMPORARY PARTITION `%s` "
                        "VALUES IN (%s) "
                        + dc + " BUCKETS 1"
                    ) % (tbl, temp_name, list_vals)
                    try:
                        _execute(sql_add, db=db)
                    except Exception as e:
                        yield "data: %s\n\n" % json.dumps({
                            "db": db, "table": tbl, "partition_name": pname,
                            "step": "temp_add", "ok": False, "error": str(e),
                        })
                        fail += 1
                        _write_audit(audit_dir, db, tbl, pname, _generate_recovery_sql(part), sql_add, "(未替换)", False, str(e), part)
                        continue
                else:
                    fmt_end = _format_values(end_key_raw, kt)
                    dc = "DISTRIBUTED BY RANDOM" if dist_key == "RANDOM" else "DISTRIBUTED BY HASH(%s)" % dist_key
                    first_kt = key_types.split(",")[0].strip() if key_types else ""
                    if start_key_raw and has_dd and not _is_type_min(start_key_raw, first_kt):
                        fmt_start = _format_values(start_key_raw, kt)
                        sql_add = (
                            "ALTER TABLE `%s` ADD TEMPORARY PARTITION `%s` "
                            "VALUES [(%s), (%s)) "
                            + dc + " BUCKETS 1"
                        ) % (tbl, temp_name, fmt_start, fmt_end)
                    else:
                        sql_add = (
                            "ALTER TABLE `%s` ADD TEMPORARY PARTITION `%s` "
                            "VALUES LESS THAN (%s) "
                            + dc + " BUCKETS 1"
                        ) % (tbl, temp_name, fmt_end)
                    try:
                        _execute(sql_add, db=db)
                    except Exception as e:
                        yield "data: %s\n\n" % json.dumps({
                            "db": db, "table": tbl, "partition_name": pname,
                            "step": "temp_add", "ok": False, "error": str(e),
                        })
                        fail += 1
                        _write_audit(audit_dir, db, tbl, pname, _generate_recovery_sql(part), sql_add, "(未替换)", False, str(e), part)
                        continue

                # STEP 2: REPLACE PARTITION（交换临时分区和原分区）
                replace_sql = "ALTER TABLE `%s`.`%s` REPLACE PARTITION (`%s`) WITH TEMPORARY PARTITION (`%s`)" % (db, tbl, pname, temp_name)
                try:
                    _execute("ALTER TABLE `%s` REPLACE PARTITION (`%s`) WITH TEMPORARY PARTITION (`%s`)" % (tbl, pname, temp_name), db=db)
                except Exception as e:
                    # REPLACE 失败：清理临时分区
                    try:
                        _execute("ALTER TABLE `%s` DROP TEMPORARY PARTITION `%s`" % (tbl, temp_name), db=db)
                    except:
                        pass
                    yield "data: %s\n\n" % json.dumps({
                        "db": db, "table": tbl, "partition_name": pname,
                        "step": "replace", "ok": False, "error": str(e),
                    })
                    fail += 1
                    _write_audit(audit_dir, db, tbl, pname, _generate_recovery_sql(part), sql_add, replace_sql, False, str(e), part)
                    continue

                _write_audit(audit_dir, db, tbl, pname, _generate_recovery_sql(part), sql_add, replace_sql, True, part=part)
                yield "data: %s\n\n" % json.dumps({
                    "db": db, "table": tbl, "partition_name": pname,
                    "step": "temp_replace", "ok": True, "error": None,
                })
                success += 1

            if dyn_partition:
                try:
                    _execute(
                        'ALTER TABLE `%s` SET ("dynamic_partition.enable" = "true")' % tbl, db=db)
                except Exception as e:
                    yield "data: %s\n\n" % json.dumps({
                        "db": db, "table": tbl, "step": "enable_dyn",
                        "ok": False, "error": "恢复动态分区失败: %s" % e,
                    })

        summary = {"status": "done", "success": success, "fail": fail,
                   "total": len(partitions), "audit_dir": audit_dir}
        yield "data: %s\n\n" % json.dumps(summary)

    return Response(stream_with_context(generate()), mimetype="text/event-stream")

@app.route("/api/execute", methods=["POST"])
def api_execute():
    data = request.get_json(force=True)
    partitions = data.get("partitions", [])

    cache = session.get("scan_cache", [])
    cache_map = {(c["db"], c["table"], c["partition_name"]): c for c in cache}

    full_partitions = []
    for p in partitions:
        key = (p["db"], p["table"], p["partition_name"])
        full_partitions.append(cache_map.get(key, p))

    groups = OrderedDict()
    for p in full_partitions:
        gk = (p["db"], p["table"])
        groups.setdefault(gk, []).append(p)

    results = []
    audit_dir = os.path.join(
        os.environ.get("OUTPUT_DIR", "./doris_partition_optimize"),
        "audit_" + datetime.now().strftime("%Y%m%d_%H%M%S"))
    os.makedirs(audit_dir, exist_ok=True)

    for (db, tbl), parts in groups.items():
        dyn_partition = parts[0].get("dynamic_partition", False)
        dist_key = _format_dist_key(parts[0].get("dist_key", ""))
        key_types = parts[0].get("key_types", "")

        # 表级别关闭动态分区
        if dyn_partition:
            try:
                _execute(
                    'ALTER TABLE `%s` SET ("dynamic_partition.enable" = "false")' % tbl, db=db)
            except Exception as e:
                results.append({
                    "db": db, "table": tbl, "step": "disable_dyn",
                    "ok": False, "error": "关闭动态分区失败: %s" % e,
                })
                continue

        for part in parts:
            pname = part["partition_name"]
            start_key_raw = part.get("start_key", "")
            end_key_raw = part.get("end_key", "")
            has_dd = part.get("has_double_dot", False)
            kt = part.get("key_types", key_types)

            # STEP 1: 生成临时分区名（后续在 ADD 时使用）
            temp_name = "ot_" + pname
            if len(temp_name) > 50:
                temp_name = "ot_" + pname[:46]
            # 清理可能的残留临时分区
            try:
                _execute("ALTER TABLE `%s` DROP TEMPORARY PARTITION `%s`" % (tbl, temp_name), db=db)
            except:
                pass
            drop_sql = ""  # placeholder

            # ADD
            partition_type = part.get("partition_type", "RANGE")
            if partition_type == "LIST":
                list_vals = part.get("list_values", "")
                dc = "DISTRIBUTED BY RANDOM" if dist_key == "RANDOM" else "DISTRIBUTED BY HASH(%s)" % dist_key
                try:
                    sql_add = (
                        "ALTER TABLE `%s` ADD PARTITION `%s` "
                        "VALUES IN (%s) "
                        + dc + " BUCKETS 1"
                    ) % (tbl, pname, list_vals)
                    _execute(sql_add, db=db)
                except Exception as e:
                    results.append({
                        "db": db, "table": tbl, "partition_name": pname,
                        "step": "temp_add", "ok": False, "error": str(e),
                    })
                    _write_audit(audit_dir, db, tbl, pname, _generate_recovery_sql(part), sql_add, "(未替换)", False, str(e), part)
                    continue
            else:
                fmt_end = _format_values(end_key_raw, kt)
                dc = "DISTRIBUTED BY RANDOM" if dist_key == "RANDOM" else "DISTRIBUTED BY HASH(%s)" % dist_key
                first_kt = key_types.split(",")[0].strip() if key_types else ""
                try:
                    if start_key_raw and has_dd and not _is_type_min(start_key_raw, first_kt):
                        fmt_start = _format_values(start_key_raw, kt)
                        sql_add = (
                            "ALTER TABLE `%s` ADD PARTITION `%s` "
                            "VALUES [(%s), (%s)) "
                            + dc + " BUCKETS 1"
                        ) % (tbl, pname, fmt_start, fmt_end)
                    else:
                        sql_add = (
                            "ALTER TABLE `%s` ADD PARTITION `%s` "
                            "VALUES LESS THAN (%s) "
                            + dc + " BUCKETS 1"
                        ) % (tbl, pname, fmt_end)
                    _execute(sql_add, db=db)
                except Exception as e:
                    results.append({
                        "db": db, "table": tbl, "partition_name": pname,
                            "step": "add", "ok": False, "error": str(e),
                    })
                    _write_audit(audit_dir, db, tbl, pname, _generate_recovery_sql(part), drop_sql, sql_add, False, str(e), part)
                    continue

            # STEP 2: REPLACE PARTITION
            replace_sql = "ALTER TABLE `%s`.`%s` REPLACE PARTITION (`%s`) WITH TEMPORARY PARTITION (`%s`)" % (db, tbl, pname, temp_name)
            try:
                _execute("ALTER TABLE `%s` REPLACE PARTITION (`%s`) WITH TEMPORARY PARTITION (`%s`)" % (tbl, pname, temp_name), db=db)
            except Exception as e:
                try:
                    _execute("ALTER TABLE `%s` DROP TEMPORARY PARTITION `%s`" % (tbl, temp_name), db=db)
                except:
                    pass
                results.append({
                    "db": db, "table": tbl, "partition_name": pname,
                    "step": "replace", "ok": False, "error": str(e),
                })
                _write_audit(audit_dir, db, tbl, pname, _generate_recovery_sql(part), sql_add, replace_sql, False, str(e), part)
                continue

            _write_audit(audit_dir, db, tbl, pname, _generate_recovery_sql(part), sql_add, replace_sql, True, part=part)
            results.append({
                "db": db, "table": tbl, "partition_name": pname,
                "step": "temp_replace", "ok": True, "error": None,
            })

        # 表级别恢复动态分区
        if dyn_partition:
            try:
                _execute(
                    'ALTER TABLE `%s` SET ("dynamic_partition.enable" = "true")' % tbl, db=db)
            except Exception as e:
                results.append({
                    "db": db, "table": tbl, "step": "enable_dyn",
                    "ok": False, "error": "恢复动态分区失败: %s" % e,
                })

    success = sum(1 for r in results if r["ok"])
    fail = sum(1 for r in results if not r["ok"])

    return jsonify({
        "ok": True, "total": len(partitions),
        "success": success, "fail": fail,
        "audit_dir": audit_dir, "results": results,
    })


# ──────────────────────────── 页面 ────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5800, debug=False, use_reloader=False)


