import json
import os
import sys
import time

if getattr(sys, "implementation", None) and sys.implementation.name != "micropython" and __name__ == "sqlite3":
    import importlib.util
    import sysconfig as _sysconfig

    _std_dir = os.path.join(_sysconfig.get_paths()["stdlib"], "sqlite3")
    _spec = importlib.util.spec_from_file_location(
        "sqlite3", os.path.join(_std_dir, "__init__.py"), submodule_search_locations=[_std_dir]
    )
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules["sqlite3"] = _mod
    _spec.loader.exec_module(_mod)
else:

    class Error(Exception):
        pass

    class DatabaseError(Error):
        pass

    def _now_timestamp_str():
        t = time.localtime()
        return "%04d-%02d-%02d %02d:%02d:%02d" % (t[0], t[1], t[2], t[3], t[4], t[5])

    def _next_row_id(rows, id_col):
        max_id = 0
        for r in rows:
            v = r.get(id_col)
            if isinstance(v, int) and v > max_id:
                max_id = v
        return max_id + 1

    def _split_sql_csv(text):
        tokens = []
        buf = []
        depth = 0
        in_quote = None
        for ch in text:
            if in_quote:
                buf.append(ch)
                if ch == in_quote:
                    in_quote = None
            elif ch in ("'", '"'):
                in_quote = ch
                buf.append(ch)
            elif ch == "(":
                depth += 1
                buf.append(ch)
            elif ch == ")":
                if depth > 0:
                    depth -= 1
                buf.append(ch)
            elif ch == "," and depth == 0:
                tokens.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        if buf:
            tokens.append("".join(buf).strip())
        return tokens

    def _parse_insert_values(sql_clean, cols, params):
        """VALUES (?, ?, 'A', ?, ?) のようにプレースホルダとSQLリテラルが混在するINSERT句を正確にマッピングする"""
        sql_upper = sql_clean.upper()
        val_idx = sql_upper.find("VALUES")
        row_map = {}
        if val_idx == -1:
            for i, col in enumerate(cols):
                row_map[col] = params[i] if params and i < len(params) else None
            return row_map

        sub = sql_clean[val_idx + 6 :].strip()
        lp, rp = sub.find("("), sub.rfind(")")
        tokens = _split_sql_csv(sub[lp + 1 : rp]) if (lp != -1 and rp != -1) else []

        p_idx = 0
        for i, col in enumerate(cols):
            tok = tokens[i] if i < len(tokens) else "?"
            if tok == "?":
                row_map[col] = params[p_idx] if params and p_idx < len(params) else None
                p_idx += 1
            elif tok.upper() == "CURRENT_TIMESTAMP":
                row_map[col] = _now_timestamp_str()
            elif tok.upper() == "NULL":
                row_map[col] = None
            elif (tok.startswith("'") and tok.endswith("'")) or (tok.startswith('"') and tok.endswith('"')):
                row_map[col] = tok[1:-1]
            else:
                try:
                    row_map[col] = int(tok)
                except ValueError:
                    row_map[col] = tok
        return row_map

    def atomic_save_json(json_path, tables_dict):
        tmp_path = json_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(tables_dict, f)
        try:
            os.replace(tmp_path, json_path)
        except AttributeError:
            try:
                os.remove(json_path)
            except Exception:
                pass
            os.rename(tmp_path, json_path)

    class Connection:
        def __init__(self, database, timeout=30.0):
            self.database = database
            self.db_path = database
            self.tables = {}
            self.load()

        def load(self):
            json_path = self.db_path.replace(".sqlite3", ".json")
            if os.path.exists(json_path):
                try:
                    with open(json_path, "r", encoding="utf-8") as f:
                        self.tables = json.load(f)
                except Exception:
                    self.tables = {}
            else:
                self.tables = {}

        def save(self):
            json_path = self.db_path.replace(".sqlite3", ".json")
            dir_name = os.path.dirname(json_path)
            if dir_name and not os.path.exists(dir_name):
                try:
                    os.makedirs(dir_name)
                except Exception:
                    pass
            try:
                atomic_save_json(json_path, self.tables)
            except Exception as e:
                print(f"Failed to save JSON DB: {e}")

        def cursor(self):
            return Cursor(self)

        def commit(self):
            self.save()

        def rollback(self):
            self.load()

        def close(self):
            pass

    def connect(database, timeout=30.0):
        return Connection(database, timeout)


    class Cursor:
        def __init__(self, connection):
            self.connection = connection
            self.results = []
            self.index = 0
            self.rowcount = 0
            self.lastrowid = None

        def fetchone(self):
            if self.index < len(self.results):
                r = self.results[self.index]
                self.index += 1
                return r
            return None

        def fetchall(self):
            res = self.results[self.index :]
            self.index = len(self.results)
            return res

        def execute(self, sql, params=None):
            self.results = []
            self.index = 0
            self.rowcount = 0

            sql_clean = " ".join(sql.strip().split())
            sql_upper = sql_clean.upper()

            if "PRAGMA JOURNAL_MODE=WAL" in sql_upper:
                self.results = [("wal",)]
                return self

            if "PRAGMA SYNCHRONOUS" in sql_upper or "PRAGMA BUSY_TIMEOUT" in sql_upper:
                self.results = [("normal",)]
                return self

            if "PRAGMA TABLE_INFO" in sql_upper:
                idx = sql_upper.find("TABLE_INFO")
                sub = sql_clean[idx + 10 :].strip()
                start, end = sub.find("("), sub.find(")")
                if start != -1 and end != -1:
                    table_name = sub[start + 1 : end].strip()
                    if table_name == "static_hosts":
                        self.results = [
                            (0, "host_id", "INTEGER", 0, None, 1),
                            (1, "hostname", "TEXT", 1, None, 0),
                            (2, "ip_address", "TEXT", 0, None, 0),
                            (3, "created_at", "DATETIME", 0, "CURRENT_TIMESTAMP", 0),
                            (4, "updated_at", "DATETIME", 0, "CURRENT_TIMESTAMP", 0),
                        ]
                    elif table_name == "other_proxies":
                        self.results = [
                            (0, "proxy_id", "INTEGER", 0, None, 1),
                            (1, "node_id", "TEXT", 0, None, 0),
                            (2, "ip_address", "TEXT", 1, None, 0),
                            (3, "port", "INTEGER", 0, "53080", 0),
                            (4, "token", "TEXT", 1, None, 0),
                            (5, "discovery_method", "TEXT", 1, None, 0),
                            (6, "last_seen", "DATETIME", 0, "CURRENT_TIMESTAMP", 0),
                            (7, "is_active", "BOOLEAN", 0, "1", 0),
                        ]
                return self

            if sql_upper.startswith("CREATE TABLE"):
                sub = sql_clean[12:].strip()
                if sub.upper().startswith("IF NOT EXISTS"):
                    sub = sub[13:].strip()
                table_name = ""
                for char in sub:
                    if ("a" <= char <= "z") or ("A" <= char <= "Z") or ("0" <= char <= "9") or char == "_":
                        table_name += char
                    else:
                        break
                if table_name and table_name not in self.connection.tables:
                    self.connection.tables[table_name] = []
                return self

            if sql_upper.startswith("ALTER TABLE"):
                parts = sql_clean.split()
                if len(parts) >= 6 and parts[3].upper() == "ADD" and parts[4].upper() == "COLUMN":
                    table_name, col_name = parts[2], parts[5]
                    if table_name in self.connection.tables:
                        for r in self.connection.tables[table_name]:
                            r.setdefault(col_name, None)
                return self

            if sql_upper.startswith("CREATE INDEX") or sql_upper.startswith("CREATE UNIQUE INDEX"):
                return self

            if sql_upper.startswith("DELETE FROM"):
                table_name = sql_clean.split()[2]
                self.connection.tables.setdefault(table_name, [])
                if "WHERE" not in sql_upper:
                    self.rowcount = len(self.connection.tables[table_name])
                    self.connection.tables[table_name] = []
                else:
                    where_clause = sql_clean[sql_upper.index("WHERE") + 5 :].strip()
                    self.connection.tables[table_name], deleted = self._filter_out(table_name, where_clause, params)
                    self.rowcount = len(deleted)
                return self


            if sql_upper.startswith("INSERT"):
                val_pos = sql_upper.find("VALUES")
                head = sql_clean[:val_pos] if val_pos != -1 else sql_clean
                into_idx = head.upper().find("INTO")
                sub = head[into_idx + 4 :].strip() if into_idx != -1 else ""
                table_name = ""
                for char in sub:
                    if ("a" <= char <= "z") or ("A" <= char <= "Z") or ("0" <= char <= "9") or char == "_":
                        table_name += char
                    else:
                        break

                start_cols, end_cols = sub.find("("), sub.find(")")
                cols = (
                    [c.strip() for c in sub[start_cols + 1 : end_cols].split(",")]
                    if (start_cols != -1 and end_cols != -1)
                    else []
                )

                if table_name:
                    rows = self.connection.tables.setdefault(table_name, [])
                    now_str = _now_timestamp_str()
                    new_row = {}
                    if table_name == "static_hosts":
                        new_row["host_id"] = _next_row_id(rows, "host_id")
                        new_row["ip_address"] = None
                        new_row["created_at"] = now_str
                        new_row["updated_at"] = now_str
                    elif table_name == "self_records":
                        new_row["record_id"] = _next_row_id(rows, "record_id")
                        new_row["created_at"] = now_str
                        new_row["updated_at"] = now_str
                    elif table_name == "other_proxies":
                        new_row["proxy_id"] = _next_row_id(rows, "proxy_id")
                        new_row["node_id"] = None
                        new_row["port"] = 53080
                        new_row["last_seen"] = now_str
                        new_row["is_active"] = 1
                    elif table_name == "other_records":
                        new_row["record_id"] = _next_row_id(rows, "record_id")
                        new_row["received_at"] = now_str
                    elif table_name == "merged_records":
                        new_row["record_id"] = _next_row_id(rows, "record_id")
                        new_row["created_at"] = now_str
                        new_row["updated_at"] = now_str

                    new_row.update(_parse_insert_values(sql_clean, cols, params))
                    rows.append(new_row)
                    self.rowcount = 1
                    for id_key in ("host_id", "record_id", "proxy_id"):
                        if id_key in new_row:
                            self.lastrowid = new_row[id_key]
                            break
                return self


            if sql_upper.startswith("UPDATE"):
                table_name = sql_clean.split()[1]
                set_idx = sql_upper.find("SET")
                where_idx = sql_upper.find("WHERE")
                if set_idx != -1:
                    set_clause = (
                        sql_clean[set_idx + 3 : where_idx].strip()
                        if where_idx != -1
                        else sql_clean[set_idx + 3 :].strip()
                    )
                    where_clause = sql_clean[where_idx + 5 :].strip() if where_idx != -1 else None
                    rows = self.connection.tables.setdefault(table_name, [])

                    param_idx = 0
                    is_ttl_dec = "ttl=ttl-?" in set_clause.replace(" ", "").lower()
                    dec_val = params[0] if (is_ttl_dec and params) else 0
                    if is_ttl_dec:
                        param_idx = 1

                    assign_specs = []
                    if not is_ttl_dec:
                        for item in _split_sql_csv(set_clause):
                            if "=" not in item:
                                continue
                            col, expr = [x.strip() for x in item.split("=", 1)]
                            expr_up = expr.upper()
                            if expr == "?":
                                pval = params[param_idx] if params and param_idx < len(params) else None
                                assign_specs.append((col, "value", pval))
                                param_idx += 1
                            elif expr_up == "CURRENT_TIMESTAMP":
                                assign_specs.append((col, "value", _now_timestamp_str()))
                            elif expr_up == "NULL":
                                assign_specs.append((col, "value", None))
                            elif expr_up.startswith("COALESCE(") and expr.endswith(")"):
                                inner_args = _split_sql_csv(expr[9:-1])
                                p_val = None
                                fb_col = col
                                if inner_args and inner_args[0] == "?":
                                    p_val = params[param_idx] if params and param_idx < len(params) else None
                                    param_idx += 1
                                if len(inner_args) >= 2:
                                    fb_col = inner_args[1]
                                assign_specs.append((col, "coalesce", (p_val, fb_col)))
                            elif (expr.startswith("'") and expr.endswith("'")) or (
                                expr.startswith('"') and expr.endswith('"')
                            ):
                                assign_specs.append((col, "value", expr[1:-1]))
                            else:
                                try:
                                    assign_specs.append((col, "value", int(expr)))
                                except ValueError:
                                    assign_specs.append((col, "value", expr))

                    where_params = params[param_idx:] if params else []
                    updated_count = 0
                    for row in rows:
                        if not where_clause or self._eval_where(row, where_clause, where_params):
                            if is_ttl_dec:
                                if "ttl" in row and row["ttl"] is not None:
                                    try:
                                        row["ttl"] = int(row["ttl"]) - int(dec_val)
                                    except (ValueError, TypeError):
                                        pass
                            else:
                                for col, kind, spec_val in assign_specs:
                                    if kind == "coalesce":
                                        pv, fb_col = spec_val
                                        row[col] = pv if pv is not None else row.get(fb_col)
                                    else:
                                        row[col] = spec_val
                            updated_count += 1
                    self.rowcount = updated_count
                return self


            if sql_upper.startswith("SELECT") or sql_upper.startswith("WITH "):
                if "WITH CANDIDATES" in sql_upper:
                    self._run_merge_records_python()
                    return self

                from_idx = sql_upper.find("FROM")
                if from_idx != -1:
                    cols_str = sql_clean[6:from_idx].strip()
                    order_idx = sql_upper.find("ORDER BY")
                    where_idx = sql_upper.find("WHERE")
                    end_table = where_idx if where_idx != -1 else (order_idx if order_idx != -1 else len(sql_clean))
                    table_name = sql_clean[from_idx + 4 : end_table].strip().split()[0]
                    if table_name == "sqlite_master":
                        self.results = []
                        return self

                    where_clause = None
                    if where_idx != -1:
                        w_end = order_idx if (order_idx != -1 and order_idx > where_idx) else len(sql_clean)
                        where_clause = sql_clean[where_idx + 5 : w_end].strip()

                    rows = self.connection.tables.setdefault(table_name, [])
                    cols = [c.strip().split(".")[-1] for c in cols_str.split(",")]
                    if cols_str == "*":
                        cols = list(rows[0].keys()) if rows else []

                    for row in rows:
                        if not where_clause or self._eval_where(row, where_clause, params):
                            self.results.append(tuple(row.get(col, None) for col in cols))
                return self

            return self

        def _eval_where(self, row, where_clause, params):
            where_clean = where_clause.replace("(", "").replace(")", "")
            where_upper = where_clean.upper()
            if " OR " in where_upper:
                norm = where_clean.replace(" or ", " OR ").replace(" Or ", " OR ")
                parts = [p.strip() for p in norm.split(" OR ")]
                param_idx = 0
                for part in parts:
                    match, consumed = self._eval_simple_cond(row, part, params[param_idx:] if params else [])
                    param_idx += consumed
                    if match:
                        return True
                return False
            if " AND " in where_upper:
                norm = where_clean.replace(" and ", " AND ").replace(" And ", " AND ")
                parts = [p.strip() for p in norm.split(" AND ")]
                param_idx = 0
                for part in parts:
                    match, consumed = self._eval_simple_cond(row, part, params[param_idx:] if params else [])
                    param_idx += consumed
                    if not match:
                        return False
                return True
            match, _ = self._eval_simple_cond(row, where_clean, params)
            return match

        def _eval_simple_cond(self, row, cond_str, params):
            cond_clean = cond_str.strip()
            cond_up = cond_clean.upper()
            if cond_up.endswith(" IS NOT NULL"):
                col = cond_clean[:-12].strip().split(".")[-1]
                return row.get(col, None) is not None, 0
            if cond_up.endswith(" IS NULL"):
                col = cond_clean[:-8].strip().split(".")[-1]
                return row.get(col, None) is None, 0

            op = None
            for candidate_op in ("<=", ">=", "!=", "=", "<", ">"):
                if candidate_op in cond_clean:
                    op = candidate_op
                    break
            if not op:
                col = cond_clean.split(".")[-1]
                return bool(row.get(col, None)), 0

            col, val_expr = [x.strip() for x in cond_clean.split(op, 1)]
            col = col.split(".")[-1]
            consumed = 0
            if val_expr == "?":
                val = params[0] if params else None
                consumed = 1
            else:
                val = val_expr.strip("'\"")
                try:
                    val = int(val)
                except ValueError:
                    pass

            row_val = row.get(col, None)
            if row_val is None or val is None:
                return False, consumed

            norm_row = int(row_val) if isinstance(row_val, bool) else row_val
            norm_val = int(val) if isinstance(val, bool) else val

            if op == "=":
                return str(norm_row) == str(norm_val), consumed
            if op == "!=":
                return str(norm_row) != str(norm_val), consumed

            try:
                r_float = float(norm_row)
                v_float = float(norm_val)
            except (ValueError, TypeError):
                return False, consumed

            if op == "<=":
                return r_float <= v_float, consumed
            if op == ">=":
                return r_float >= v_float, consumed
            if op == "<":
                return r_float < v_float, consumed
            if op == ">":
                return r_float > v_float, consumed
            return False, consumed

        def _filter_out(self, table_name, where_clause, params):
            kept, deleted = [], []
            for r in self.connection.tables[table_name]:
                if self._eval_where(r, where_clause, params):
                    deleted.append(r)
                else:
                    kept.append(r)
            return kept, deleted


        def _get_my_ips_with_masks(self):
            try:
                import scheduler

                return scheduler._get_my_ips_with_masks()
            except Exception:
                return []

        def _is_in_my_subnet(self, target_ip, my_ips_with_masks):
            try:
                import scheduler

                return scheduler.is_in_my_subnet(target_ip, my_ips_with_masks)
            except Exception:
                return False


        def _run_merge_records_python(self):
            self.connection.tables["merged_records"] = []
            candidates = []
            my_ips_with_masks = self._get_my_ips_with_masks()
            now_str = _now_timestamp_str()

            for r in self.connection.tables.get("self_records", []):
                ip = r.get("ip_address", "")
                if not ip or ip.startswith("127.") or ip == "::1":
                    continue
                method = r.get("resolution_method")
                is_self = method in ("static", "self_ip") or self._is_in_my_subnet(ip, my_ips_with_masks)
                source_type = "self" if is_self else "other"
                priority = 1 if method == "static" else (2 if is_self else 3)
                candidates.append(
                    {
                        "hostname": r.get("hostname"),
                        "ip_address": ip,
                        "record_type": r.get("record_type", "A"),
                        "ttl": r.get("ttl", 120),
                        "source_type": source_type,
                        "source_record_id": r.get("record_id", 0),
                        "registered_at": r.get("updated_at") or now_str,
                        "priority": priority,
                    }
                )

            for r in self.connection.tables.get("other_records", []):
                ip = r.get("ip_address", "")
                if not ip or ip.startswith("127.") or ip == "::1":
                    continue
                is_self = self._is_in_my_subnet(ip, my_ips_with_masks)
                candidates.append(
                    {
                        "hostname": r.get("hostname"),
                        "ip_address": ip,
                        "record_type": r.get("record_type", "A"),
                        "ttl": r.get("ttl", 120),
                        "source_type": "self" if is_self else "other",
                        "source_record_id": r.get("record_id", 0),
                        "registered_at": r.get("received_at") or now_str,
                        "priority": 3,
                    }
                )

            by_host = {}
            for c in candidates:
                by_host.setdefault(c["hostname"], []).append(c)

            merged = []
            for _host, items in by_host.items():
                items.sort(key=lambda x: x["priority"])
                best_prio = items[0]["priority"]
                same_prio = [x for x in items if x["priority"] == best_prio]
                same_prio.sort(key=lambda x: (x["registered_at"], x["source_record_id"]), reverse=True)
                best = same_prio[0]
                merged.append(
                    {
                        "record_id": len(merged) + 1,
                        "hostname": best["hostname"],
                        "ip_address": best["ip_address"],
                        "record_type": best["record_type"],
                        "ttl": best["ttl"],
                        "source_type": best["source_type"],
                        "source_record_id": best["source_record_id"],
                        "created_at": now_str,
                        "updated_at": now_str,
                    }
                )

            self.connection.tables["merged_records"] = merged

