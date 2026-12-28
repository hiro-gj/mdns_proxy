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

    def _is_not_found_error(exc):
        return isinstance(exc, OSError) and getattr(exc, "errno", None) == 2

    def atomic_save_json(json_path, tables_dict):
        tmp_path = json_path + ".tmp"
        bak_path = json_path + ".bak"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(tables_dict, f)
                if hasattr(f, "flush"):
                    f.flush()
            try:
                os.replace(tmp_path, json_path)
            except AttributeError:
                # os.replace 未提供FS向け: 旧版を先に削除せず .bak 退避し、置換失敗時は旧版を復元する
                has_orig = False
                try:
                    os.stat(json_path)
                    has_orig = True
                except OSError as st_err:
                    if not _is_not_found_error(st_err):
                        raise
                if has_orig:
                    try:
                        os.remove(bak_path)
                    except OSError as rm_err:
                        if not _is_not_found_error(rm_err):
                            raise
                    os.rename(json_path, bak_path)
                try:
                    os.rename(tmp_path, json_path)
                except Exception:
                    if has_orig:
                        try:
                            os.rename(bak_path, json_path)
                        except Exception:
                            pass
                    raise
        except Exception:
            try:
                os.remove(tmp_path)
            except Exception:
                pass
            raise

    VOLATILE_TABLES = ("self_records", "other_records", "merged_records", "other_proxies")
    _LOOKUP_MERGED_SQL = (
        "SELECT ip_address, ttl, source_type, record_type FROM merged_records WHERE hostname = ? OR hostname = ?"
    )
    _LOOKUP_SELF_METHOD_SQL = "SELECT resolution_method FROM self_records WHERE hostname = ? OR hostname = ?"

    _STATS = {
        "loads": 0,
        "saves": 0,
        "save_failures": 0,
        "last_save_ms": 0,
        "max_save_ms": 0,
        "db_oom": 0,
    }
    _STORES = {}

    def _mono_ms():
        if hasattr(time, "ticks_ms"):
            return time.ticks_ms()
        return int(time.monotonic() * 1000)

    def _diff_ms(start_ms):
        if hasattr(time, "ticks_diff"):
            return time.ticks_diff(time.ticks_ms(), start_ms)
        return int(time.monotonic() * 1000) - start_ms

    def consume_stats():
        snap = dict(_STATS)
        for k in _STATS:
            _STATS[k] = 0
        return snap

    def reset_connections(database=None):
        if database is None:
            _STORES.clear()
            return
        _STORES.pop(database.replace(".sqlite3", ".json"), None)

    def commit_if_dirty(conn, persist):
        if not conn.persist_dirty:
            return False
        payload = conn._build_persistent_payload()
        t0 = _mono_ms()
        try:
            persist(conn.db_path.replace(".sqlite3", ".json"), payload)
        except Exception as exc:
            _STATS["save_failures"] += 1
            if isinstance(exc, MemoryError) or (isinstance(exc, OSError) and getattr(exc, "errno", None) == 12):
                _STATS["db_oom"] += 1
            raise
        dt = _diff_ms(t0)
        _STATS["saves"] += 1
        _STATS["last_save_ms"] = dt
        if dt > _STATS["max_save_ms"]:
            _STATS["max_save_ms"] = dt
        conn.persist_dirty = False
        return True

    def _read_json_file(path):
        _STATS["loads"] += 1
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise DatabaseError("JSON DB root must be an object")
        return data

    def _filter_persistent_tables(raw_tables):
        return {k: v for k, v in raw_tables.items() if k not in VOLATILE_TABLES and isinstance(v, list)}

    class _StagedTablesView:
        def __init__(self, conn):
            self._conn = conn

        def _merged_keys(self):
            self._conn._check_open()
            keys = set(self._conn._store.tables.keys())
            keys.update(self._conn._staged.keys())
            return keys

        def __contains__(self, key):
            self._conn._check_open()
            return key in self._conn._staged or key in self._conn._store.tables

        def __getitem__(self, key):
            self._conn._check_open()
            if key in self._conn._staged:
                return self._conn._staged[key]
            return self._conn._store.tables[key]

        def __setitem__(self, key, value):
            self._conn._check_open()
            self._conn._staged[key] = value
            self._conn._mark_table_dirty(key)

        def get(self, key, default=None):
            self._conn._check_open()
            if key in self._conn._staged:
                return self._conn._staged[key]
            return self._conn._store.tables.get(key, default)

        def setdefault(self, key, default=None):
            self._conn._check_open()
            if key in self._conn._staged:
                return self._conn._staged[key]
            if key in self._conn._store.tables:
                return self._conn._stage_table_copy(key)
            val = [] if default is None else default
            self._conn._staged[key] = val
            self._conn._mark_table_dirty(key)
            return val

        def keys(self):
            return self._merged_keys()

        def items(self):
            return [(k, self[k]) for k in self._merged_keys()]

        def values(self):
            return [self[k] for k in self._merged_keys()]

        def __iter__(self):
            return iter(self._merged_keys())

        def __len__(self):
            return len(self._merged_keys())

    class _ResidentStore:
        def __init__(self, database):
            self.database = database
            self.json_path = database.replace(".sqlite3", ".json")
            self.tables = {}
            self.loaded = False
            self.load_error = None
            self.primary_conn = None
            self._index_rows = {}
            self._host_indexes = {}

        def invalidate_index(self, table_name=None):
            if table_name is None:
                self._index_rows.clear()
                self._host_indexes.clear()
            else:
                self._index_rows.pop(table_name, None)
                self._host_indexes.pop(table_name, None)

        def lookup_by_hostname_pair(self, table_name, k0, k1):
            rows = self.tables.get(table_name)
            if not rows:
                self._index_rows.pop(table_name, None)
                self._host_indexes.pop(table_name, None)
                return ()
            if self._index_rows.get(table_name) is not rows:
                idx = {}
                for pos, row in enumerate(rows):
                    h = row.get("hostname")
                    if h is None:
                        continue
                    key = h if type(h) is str else str(int(h) if isinstance(h, bool) else h)
                    bucket = idx.get(key)
                    if bucket is None:
                        idx[key] = [(pos, row)]
                    else:
                        bucket.append((pos, row))
                self._index_rows[table_name] = rows
                self._host_indexes[table_name] = idx
            else:
                idx = self._host_indexes[table_name]

            if k0 == k1:
                return idx.get(k0, ())
            h0 = idx.get(k0)
            h1 = idx.get(k1)
            if h0 and h1:
                combined = h0 + h1
                combined.sort(key=lambda item: item[0])
                return combined
            return h0 or h1 or ()

        def load_from_disk(self):
            self.invalidate_index()
            json_path = self.json_path
            bak_path = json_path + ".bak"
            try:
                self.tables = _filter_persistent_tables(_read_json_file(json_path))
                self.loaded = True
                self.load_error = None
                return
            except MemoryError as e:
                self.load_error = e
                _STATS["db_oom"] += 1
                raise
            except OSError as e:
                if not _is_not_found_error(e):
                    self.load_error = e
                    raise
            except Exception as e:
                try:
                    self.tables = _filter_persistent_tables(_read_json_file(bak_path))
                    self.loaded = True
                    self.load_error = None
                    print(f"Recovered JSON DB from backup after error: {e}")
                    return
                except Exception:
                    self.load_error = e
                    raise

            try:
                self.tables = _filter_persistent_tables(_read_json_file(bak_path))
            except MemoryError as e:
                self.load_error = e
                _STATS["db_oom"] += 1
                raise
            except OSError as e:
                if not _is_not_found_error(e):
                    self.load_error = e
                    raise
                self.tables = {}
            except Exception as e:
                self.load_error = e
                raise
            self.loaded = True
            self.load_error = None

        def ensure_loaded(self):
            if not self.loaded:
                self.load_from_disk()

    class Connection:
        def __init__(self, database_or_store, timeout=30.0):
            if isinstance(database_or_store, _ResidentStore):
                self._store = database_or_store
                self.database = self._store.database
            else:
                self._store = _ResidentStore(database_or_store)
                self._store.ensure_loaded()
                self.database = database_or_store
            self.db_path = self.database
            self._open = True
            self._epoch = 0
            self._staged = {}
            self._table_dirty = set()
            self._view = _StagedTablesView(self)
            self.dirty = False
            self.persist_dirty = False
            self._save_failed = False

        @property
        def tables(self):
            return self._view if self._open else None

        def _reopen(self, database):
            self.database = database
            self.db_path = database
            self._open = True
            self._staged.clear()
            self._table_dirty.clear()
            self.dirty = False
            self.persist_dirty = False
            self._save_failed = False

        def _ensure_parent_dir(self, json_path):
            dir_name = os.path.dirname(json_path)
            if dir_name and not os.path.exists(dir_name):
                os.makedirs(dir_name)

        def _persist_atomic(self, json_path, tables_dict):
            self._ensure_parent_dir(json_path)
            atomic_save_json(json_path, tables_dict)

        def _check_open(self):
            if not self._open:
                raise DatabaseError("Connection is closed")

        def _get_rows_readonly(self, table_name):
            if table_name in self._staged:
                return self._staged[table_name]
            return self._store.tables.get(table_name, ())

        def _stage_table_copy(self, table_name):
            if table_name not in self._staged:
                src = self._store.tables.get(table_name)
                self._staged[table_name] = [dict(r) for r in src] if src else []
            return self._staged[table_name]

        def _mark_table_dirty(self, table_name):
            self.dirty = True
            self._table_dirty.add(table_name)
            if table_name not in VOLATILE_TABLES:
                self.persist_dirty = True

        def _build_persistent_payload(self):
            payload = {}
            for k in set(self._store.tables.keys()) | set(self._staged.keys()):
                if k in VOLATILE_TABLES:
                    continue
                rows = self._staged[k] if k in self._staged else self._store.tables.get(k)
                if rows is not None:
                    payload[k] = rows
            return payload

        def load(self):
            self._check_open()
            self._store.load_from_disk()
            self._staged.clear()
            self._table_dirty.clear()
            self.dirty = False
            self.persist_dirty = False
            self._save_failed = False

        def save(self):
            self._check_open()
            if self._store.load_error is not None:
                raise self._store.load_error
            self.persist_dirty = True
            try:
                commit_if_dirty(self, self._persist_atomic)
                for tbl in list(self._table_dirty):
                    if tbl in self._staged:
                        self._store.tables[tbl] = self._staged[tbl]
                        self._store.invalidate_index(tbl)
                self._staged.clear()
                self._table_dirty.clear()
                self.dirty = False
                self._save_failed = False
            except Exception:
                self._save_failed = True
                raise

        def cursor(self):
            self._check_open()
            return Cursor(self)

        def commit(self):
            self._check_open()
            if self._store.load_error is not None:
                raise self._store.load_error
            if not self.dirty:
                return
            try:
                if self.persist_dirty:
                    commit_if_dirty(self, self._persist_atomic)
                for tbl in list(self._table_dirty):
                    if tbl in self._staged:
                        self._store.tables[tbl] = self._staged[tbl]
                        self._store.invalidate_index(tbl)
                self._staged.clear()
                self._table_dirty.clear()
                self.dirty = False
                self.persist_dirty = False
                self._save_failed = False
            except Exception:
                self._save_failed = True
                raise

        def rollback(self):
            self._check_open()
            if not self.dirty or self._save_failed:
                return
            self._staged.clear()
            self._table_dirty.clear()
            self.dirty = False
            self.persist_dirty = False

        def close(self):
            self._staged.clear()
            self._table_dirty.clear()
            self.dirty = False
            self.persist_dirty = False
            self._save_failed = False
            self._open = False
            self._epoch += 1

    def connect(database, timeout=30.0):
        json_path = database.replace(".sqlite3", ".json")
        store = _STORES.get(json_path)
        if store is None:
            store = _ResidentStore(database)
            store.ensure_loaded()
            _STORES[json_path] = store
        else:
            store.ensure_loaded()

        if store.primary_conn is None:
            store.primary_conn = Connection(store, timeout)
            return store.primary_conn
        if not store.primary_conn._open:
            store.primary_conn._reopen(database)
            return store.primary_conn
        return Connection(store, timeout)

    class Cursor:
        def __init__(self, connection):
            self.connection = connection
            self._epoch = connection._epoch
            self.results = []
            self.index = 0
            self.rowcount = 0
            self.lastrowid = None

        def _check_cursor_open(self):
            self.connection._check_open()
            if self._epoch != self.connection._epoch:
                raise DatabaseError("Cursor belongs to a closed connection")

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

        def executemany(self, sql, params_iter):
            """動的同期の固定列 INSERT は採番・時刻取得をバッチあたり一度だけ行う。"""
            self._check_cursor_open()
            self.results = []
            self.rowcount = self.index = 0
            if sql == (
                "INSERT INTO merged_records (hostname, ip_address, record_type, ttl, source_type, source_record_id) "
                "VALUES (?, ?, ?, ?, ?, ?)"
            ):
                table = "merged_records"
                cols = ("hostname", "ip_address", "record_type", "ttl", "source_type", "source_record_id")
            elif sql == (
                "INSERT INTO other_records (source_proxy_id, hostname, ip_address, record_type, ttl) "
                "VALUES (?, ?, ?, ?, ?)"
            ):
                table = "other_records"
                cols = ("source_proxy_id", "hostname", "ip_address", "record_type", "ttl")
            else:
                raise DatabaseError("Unsupported batch statement")

            rows = self.connection._stage_table_copy(table)
            next_id = _next_row_id(rows, "record_id")
            timestamp = _now_timestamp_str()
            for params in params_iter:
                if len(params) != len(cols):
                    raise DatabaseError("Wrong number of batch parameters")
                row = dict(zip(cols, params))
                row["record_id"] = next_id
                if table == "other_records":
                    row["received_at"] = timestamp
                else:
                    row["created_at"] = row["updated_at"] = timestamp
                rows.append(row)
                next_id += 1
                self.rowcount += 1
            if self.rowcount:
                self.connection._mark_table_dirty(table)
            return self

        def execute(self, sql, params=None):
            self._check_cursor_open()
            self.results = []
            self.index = 0
            self.rowcount = 0

            if (
                (sql == _LOOKUP_MERGED_SQL or sql == _LOOKUP_SELF_METHOD_SQL)
                and isinstance(params, (tuple, list))
                and len(params) == 2
                and type(params[0]) is str
                and type(params[1]) is str
            ):
                is_merged = sql == _LOOKUP_MERGED_SQL
                tbl_key = "merged_records" if is_merged else "self_records"
                if tbl_key not in self.connection._staged:
                    hits = self.connection._store.lookup_by_hostname_pair(tbl_key, params[0], params[1])
                    if is_merged:
                        self.results = [
                            (r.get("ip_address"), r.get("ttl"), r.get("source_type"), r.get("record_type"))
                            for _, r in hits
                        ]
                    else:
                        self.results = [(r.get("resolution_method"),) for _, r in hits]
                    return self

            sql_clean = " ".join(sql.strip().split())
            if not sql_clean:
                return self
            sql_upper = sql_clean.upper()
            sp_idx = sql_upper.find(" ")
            cmd = sql_upper[:sp_idx] if sp_idx != -1 else sql_upper

            if cmd == "SELECT":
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

                    rows = self.connection._get_rows_readonly(table_name)
                    if not rows:
                        return self

                    compiled_where = None
                    if where_idx != -1:
                        w_end = order_idx if (order_idx != -1 and order_idx > where_idx) else len(sql_clean)
                        compiled_where = self._compile_where(sql_clean[where_idx + 5 : w_end].strip(), params)

                    cols = (
                        list(rows[0].keys())
                        if cols_str == "*"
                        else [c.strip().split(".")[-1] for c in cols_str.split(",")]
                    )
                    res_append = self.results.append
                    if compiled_where is None:
                        for row in rows:
                            res_append(tuple(row.get(col, None) for col in cols))
                    else:
                        match_fn = self._match_where
                        for row in rows:
                            if match_fn(row, compiled_where):
                                res_append(tuple(row.get(col, None) for col in cols))
                return self

            if cmd == "PRAGMA":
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
                if (
                    table_name
                    and table_name not in self.connection._staged
                    and table_name not in self.connection._store.tables
                ):
                    self.connection._staged[table_name] = []
                    self.connection._mark_table_dirty(table_name)
                return self

            if sql_upper.startswith("ALTER TABLE"):
                parts = sql_clean.split()
                if len(parts) >= 6 and parts[3].upper() == "ADD" and parts[4].upper() == "COLUMN":
                    table_name, col_name = parts[2], parts[5]
                    cur_rows = self.connection._get_rows_readonly(table_name)
                    if cur_rows and any(col_name not in r for r in cur_rows):
                        staged_rows = self.connection._stage_table_copy(table_name)
                        for r in staged_rows:
                            if col_name not in r:
                                r[col_name] = None
                        self.connection._mark_table_dirty(table_name)
                return self

            if sql_upper.startswith("CREATE INDEX") or sql_upper.startswith("CREATE UNIQUE INDEX"):
                return self

            if sql_upper.startswith("DELETE FROM"):
                table_name = sql_clean.split()[2]
                cur_rows = self.connection._get_rows_readonly(table_name)
                if not cur_rows:
                    self.rowcount = 0
                    return self
                if "WHERE" not in sql_upper:
                    self.rowcount = len(cur_rows)
                    self.connection._staged[table_name] = []
                    self.connection._mark_table_dirty(table_name)
                else:
                    where_clause = sql_clean[sql_upper.index("WHERE") + 5 :].strip()
                    compiled_where = self._compile_where(where_clause, params)
                    already_staged = table_name in self.connection._staged
                    kept = []
                    deleted_count = 0
                    match_fn = self._match_where
                    for r in cur_rows:
                        if match_fn(r, compiled_where):
                            deleted_count += 1
                        else:
                            kept.append(r if already_staged else dict(r))
                    self.rowcount = deleted_count
                    if deleted_count > 0:
                        self.connection._staged[table_name] = kept
                        self.connection._mark_table_dirty(table_name)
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
                    rows = self.connection._stage_table_copy(table_name)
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
                    self.connection._mark_table_dirty(table_name)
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
                    cur_rows = self.connection._get_rows_readonly(table_name)
                    if not cur_rows:
                        self.rowcount = 0
                        return self
                    set_clause = (
                        sql_clean[set_idx + 3 : where_idx].strip()
                        if where_idx != -1
                        else sql_clean[set_idx + 3 :].strip()
                    )
                    where_clause = sql_clean[where_idx + 5 :].strip() if where_idx != -1 else None
                    already_staged = table_name in self.connection._staged
                    rows = self.connection._stage_table_copy(table_name)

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
                    compiled_where = self._compile_where(where_clause, where_params) if where_clause else None
                    match_fn = self._match_where
                    updated_count = 0
                    data_changed = False
                    for row in rows:
                        if compiled_where is None or match_fn(row, compiled_where):
                            if is_ttl_dec:
                                if "ttl" in row and row["ttl"] is not None:
                                    try:
                                        old_ttl = row["ttl"]
                                        new_ttl = int(old_ttl) - int(dec_val)
                                        if new_ttl != old_ttl:
                                            row["ttl"] = new_ttl
                                            data_changed = True
                                    except (ValueError, TypeError):
                                        pass
                            else:
                                for col, kind, spec_val in assign_specs:
                                    old_val = row.get(col)
                                    if kind == "coalesce":
                                        pv, fb_col = spec_val
                                        new_val = pv if pv is not None else row.get(fb_col)
                                    else:
                                        new_val = spec_val
                                    if col not in row or old_val != new_val:
                                        row[col] = new_val
                                        data_changed = True
                            updated_count += 1
                    self.rowcount = updated_count
                    if data_changed:
                        self.connection._mark_table_dirty(table_name)
                    elif not already_staged:
                        self.connection._staged.pop(table_name, None)
                return self

            return self

        def _compile_simple_cond(self, cond_str, params, p_idx):
            cond_clean = cond_str.strip()
            cond_up = cond_clean.upper()
            if cond_up.endswith(" IS NOT NULL"):
                return (cond_clean[:-12].strip().split(".")[-1], "is_not_null", None, None), p_idx
            if cond_up.endswith(" IS NULL"):
                return (cond_clean[:-8].strip().split(".")[-1], "is_null", None, None), p_idx

            op = None
            for candidate_op in ("<=", ">=", "!=", "=", "<", ">"):
                if candidate_op in cond_clean:
                    op = candidate_op
                    break
            if not op:
                return (cond_clean.split(".")[-1], "truthy", None, None), p_idx

            col, val_expr = cond_clean.split(op, 1)
            col = col.strip().split(".")[-1]
            val_expr = val_expr.strip()
            if val_expr == "?":
                val = params[p_idx] if (params and p_idx < len(params)) else None
                p_idx += 1
            else:
                val = val_expr.strip("'\"")
                try:
                    val = int(val)
                except ValueError:
                    pass

            if val is None:
                return (col, "never", None, None), p_idx
            norm_val = int(val) if isinstance(val, bool) else val
            if op in ("=", "!="):
                return (col, op, norm_val, str(norm_val)), p_idx
            try:
                v_float = float(norm_val)
            except (ValueError, TypeError):
                return (col, "never", None, None), p_idx
            return (col, op, v_float, None), p_idx

        def _compile_where(self, where_clause, params):
            where_clean = where_clause.replace("(", "").replace(")", "")
            where_upper = where_clean.upper()
            p_idx = 0
            if " OR " in where_upper:
                norm = where_clean.replace(" or ", " OR ").replace(" Or ", " OR ")
                conds = []
                for part in norm.split(" OR "):
                    c, p_idx = self._compile_simple_cond(part, params, p_idx)
                    conds.append(c)
                return ("or", conds)
            if " AND " in where_upper:
                norm = where_clean.replace(" and ", " AND ").replace(" And ", " AND ")
                conds = []
                for part in norm.split(" AND "):
                    c, p_idx = self._compile_simple_cond(part, params, p_idx)
                    conds.append(c)
                return ("and", conds)
            c, _ = self._compile_simple_cond(where_clean, params, 0)
            return ("one", (c,))

        def _match_single(self, row, cond):
            col, op, val, val_str = cond
            row_val = row.get(col, None)
            if op == "=":
                if row_val is None:
                    return False
                if row_val == val and not isinstance(row_val, bool):
                    return True
                return str(int(row_val) if isinstance(row_val, bool) else row_val) == val_str
            if op == "!=":
                if row_val is None:
                    return False
                return str(int(row_val) if isinstance(row_val, bool) else row_val) != val_str
            if op == "is_not_null":
                return row_val is not None
            if op == "is_null":
                return row_val is None
            if op == "truthy":
                return bool(row_val)
            if op == "never" or row_val is None:
                return False
            try:
                r_float = float(int(row_val) if isinstance(row_val, bool) else row_val)
            except (ValueError, TypeError):
                return False
            if op == "<=":
                return r_float <= val
            if op == ">=":
                return r_float >= val
            if op == "<":
                return r_float < val
            if op == ">":
                return r_float > val
            return False

        def _match_where(self, row, compiled):
            mode, conds = compiled
            if mode == "one":
                return self._match_single(row, conds[0])
            if mode == "or":
                for c in conds:
                    if self._match_single(row, c):
                        return True
                return False
            for c in conds:
                if not self._match_single(row, c):
                    return False
            return True
