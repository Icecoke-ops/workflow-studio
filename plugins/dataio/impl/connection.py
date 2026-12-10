"""数据库连接组件：每种数据库一个组件，输出可被多个查询组件复用的连接对象。"""

import os

from iceengine.public import Component, expand_env

_thick_initialized = False


class Connection:
    """驱动连接的外层包装：查询组件只从这里取游标，repr 绝不带密码。"""

    def __init__(self, raw, label, target, timeout, dialect):
        self._raw = raw
        self.label = label
        self.target = target
        self.timeout = timeout
        self.dialect = dialect

    def cursor(self):
        return self._raw.cursor()

    def alive(self):
        """探活；驱动自己的方式失败一律视为连接已失效。"""
        try:
            if self.dialect == "mysql":
                self._raw.ping(reconnect=False)
            elif self.dialect == "oracle":
                self._raw.ping()
            else:
                cursor = self._raw.cursor()
                try:
                    cursor.execute("SELECT 1")
                    # pyodbc 默认 autocommit=False：探活语句也会开隐式事务，顺手收掉
                    self._raw.rollback()
                finally:
                    cursor.close()
        except Exception:
            return False
        return True

    def begin_read_only(self, cursor):
        """Oracle 每次查询前开只读事务；MySQL 的会话只读在建连时设置。"""
        if self.dialect == "oracle":
            cursor.execute("SET TRANSACTION READ ONLY")

    def end_read_only(self):
        """结束本轮查询的事务：三个方言都要回滚。

        pymysql / pyodbc 默认 ``autocommit=False``，SELECT 会开事务；不回滚的话同一
        连接被下一轮 ``run_once`` 复用时，MySQL（REPEATABLE READ）会一直读第一轮
        的快照，SQL Server 则把未提交事务和锁留在库上。
        """
        try:
            self._raw.rollback()
        except Exception:
            pass

    def close(self):
        self._raw.close()

    def __repr__(self):
        return f"<{self.label} 连接 {self.target}>"

    __str__ = __repr__


def _host_schema():
    return {
        "type": "string",
        "title": "主机",
        "desc": "数据库地址，不含端口",
        "required": True,
    }


def _port_schema(default):
    return {
        "type": "integer",
        "title": "端口",
        "desc": f"默认 {default}",
        "default": default,
        "min": 1,
        "max": 65535,
    }


def _user_schema():
    return {"type": "string", "title": "用户名", "required": True}


def _password_schema():
    return {
        "type": "string",
        "title": "密码",
        "desc": "明文，或写 ${DB_PASSWORD} 引用环境变量",
        "required": True,
    }


def _timeout_schema():
    return {
        "type": "integer",
        "title": "超时（秒）",
        "desc": "建立连接与查询的超时时间",
        "default": 15,
        "min": 1,
    }


def _odbc_value(value):
    """ODBC 连接串里带分号或花括号的值要包一层花括号，} 自身再转义。"""
    return "{" + str(value).replace("}", "}}") + "}"


def _set_query_timeout(connection, timeout):
    """给 pyodbc 连接设查询超时（秒）。

    ``pyodbc.connect(timeout=)`` 只作用于登录握手，不影响之后的查询；查询超时是
    ``Connection.timeout``，不设的话一条慢查询会把整个工作流一直挂着。
    """
    connection.timeout = timeout
    return connection


def _init_oracle_thick(oracledb):
    """ORACLE_CLIENT_LIB 有值时启用 thick 模式；进程内只初始化一次。"""
    global _thick_initialized
    lib_dir = os.environ.get("ORACLE_CLIENT_LIB")
    if not lib_dir or _thick_initialized:
        return
    is_thin = getattr(oracledb, "is_thin_mode", None)
    if is_thin is not None and not is_thin():
        # 进程里已经有人初始化过 thick，不能再调 init_oracle_client（会抛 DPI-1047）
        _thick_initialized = True
        return
    try:
        oracledb.init_oracle_client(lib_dir=lib_dir)
    except Exception as exc:
        raise ValueError(
            f"启用 Oracle thick 模式失败（ORACLE_CLIENT_LIB={lib_dir}）：{exc}"
        ) from exc
    _thick_initialized = True


def _configure_oracledb(oracledb):
    """关闭 LOB 惰性读取：26.x 已移除 ``Connection.fetch_lobs``，只能改全局默认。

    不改的话 CLOB/BLOB 以 locator 返回，查询后的 rollback 会让 locator 读不出内容，
    落盘就变成对象 repr。
    """
    defaults = getattr(oracledb, "defaults", None)
    if defaults is not None and hasattr(defaults, "fetch_lobs"):
        defaults.fetch_lobs = False


class _ConnectBase(Component):
    label = ""
    dialect = ""

    @staticmethod
    def input_schema():
        return {}

    @staticmethod
    def output_schema():
        return {"db": {"type": "connection", "title": "数据库连接"}}

    def __init__(self, config):
        self.host = config["host"]
        self.port = config["port"]
        self.user = config["user"]
        self.password = expand_env(config["password"])
        self.timeout = config["timeout"]
        self._read_extra(config)
        self._connection = None

    def _read_extra(self, config):
        pass

    @property
    def target(self):
        return f"{self.host}:{self.port}"

    def invoke(self):
        connection = self._connection
        if connection is not None:
            if connection.alive():
                return {"db": connection}
            try:
                self.close()
            except Exception:
                self._connection = None
            connection = None
        if connection is None:
            try:
                raw = self._open()
            except Exception as exc:
                raise ValueError(
                    f"连接 {self.label} 失败（{self.target}，超时 {self.timeout} 秒）：{exc}"
                ) from exc
            connection = Connection(
                raw, self.label, self.target, self.timeout, self.dialect
            )
            self._connection = connection
        return {"db": connection}

    def close(self):
        try:
            if self._connection is not None:
                self._connection.close()
        finally:
            self._connection = None


class ConnectOracle(_ConnectBase):
    name = "ConnectOracle"
    title = "连接 Oracle"
    desc = "连接 Oracle，输出可供多个查询复用的连接"
    label = "Oracle"
    dialect = "oracle"

    @staticmethod
    def config_schema():
        return {
            "host": _host_schema(),
            "port": _port_schema(1521),
            "service": {
                "type": "string",
                "title": "服务名",
                "desc": "Oracle 服务名（service_name），不是 SID",
                "required": True,
            },
            "user": _user_schema(),
            "password": _password_schema(),
            "timeout": _timeout_schema(),
        }

    def _read_extra(self, config):
        self.service = config["service"]

    @property
    def target(self):
        return f"{self.host}:{self.port}/{self.service}"

    def _open(self):
        import oracledb

        _init_oracle_thick(oracledb)
        _configure_oracledb(oracledb)
        connection = oracledb.connect(
            user=self.user,
            password=self.password,
            dsn=self.target,
            tcp_connect_timeout=self.timeout,
        )
        connection.call_timeout = self.timeout * 1000
        return connection


class ConnectMySQL(_ConnectBase):
    name = "ConnectMySQL"
    title = "连接 MySQL"
    desc = "连接 MySQL，输出可供多个查询复用的连接"
    label = "MySQL"
    dialect = "mysql"

    @staticmethod
    def config_schema():
        return {
            "host": _host_schema(),
            "port": _port_schema(3306),
            "database": {
                "type": "string",
                "title": "数据库名",
                "required": True,
            },
            "charset": {
                "type": "string",
                "title": "字符集",
                "desc": "默认 utf8mb4",
                "default": "utf8mb4",
            },
            "user": _user_schema(),
            "password": _password_schema(),
            "timeout": _timeout_schema(),
        }

    def _read_extra(self, config):
        self.database = config["database"]
        self.charset = config["charset"]

    @property
    def target(self):
        return f"{self.host}:{self.port}/{self.database}"

    def _open(self):
        import pymysql

        connection = pymysql.connect(
            host=self.host,
            port=self.port,
            user=self.user,
            password=self.password,
            database=self.database,
            charset=self.charset,
            connect_timeout=self.timeout,
            read_timeout=self.timeout,
            write_timeout=self.timeout,
        )
        try:
            cursor = connection.cursor()
            try:
                cursor.execute("SET SESSION TRANSACTION READ ONLY")
            finally:
                cursor.close()
        except Exception as exc:
            connection.close()
            raise ValueError(f"设置只读会话失败：{exc}") from exc
        return connection


class ConnectSQLServer(_ConnectBase):
    name = "ConnectSQLServer"
    title = "连接 SQL Server"
    desc = "连接 SQL Server，输出可供多个查询复用的连接"
    label = "SQL Server"
    dialect = "sqlserver"

    @staticmethod
    def config_schema():
        return {
            "host": _host_schema(),
            "port": _port_schema(1433),
            "database": {
                "type": "string",
                "title": "数据库名",
                "required": True,
            },
            "driver": {
                "type": "string",
                "title": "ODBC 驱动",
                "desc": "必须是系统已安装的驱动，默认 ODBC Driver 17 for SQL Server",
                "default": "ODBC Driver 17 for SQL Server",
            },
            "encrypt": {
                "type": "enum",
                "title": "加密连接",
                "desc": "不加密可连旧版 SQL Server；加密需要可信证书",
                "default": "no",
                "choices": [
                    {"value": "no", "label": "不加密"},
                    {"value": "yes", "label": "加密"},
                ],
            },
            "trust_certificate": {
                "type": "boolean",
                "title": "信任服务器证书",
                "desc": "服务器用自签名证书时勾选",
                "default": False,
            },
            "user": _user_schema(),
            "password": _password_schema(),
            "timeout": _timeout_schema(),
        }

    def _read_extra(self, config):
        self.database = config["database"]
        self.driver = config["driver"]
        self.encrypt = config["encrypt"]
        self.trust_certificate = config["trust_certificate"]

    @property
    def target(self):
        return f"{self.host}:{self.port}/{self.database}"

    def _open(self):
        import pyodbc

        available = pyodbc.drivers()
        if self.driver not in available:
            raise ValueError(
                f"未安装 ODBC 驱动：{self.driver}（可用：{'、'.join(available) or '无'}）"
            )
        parts = [
            f"DRIVER={{{self.driver}}}",
            f"SERVER={self.host},{self.port}",
            f"DATABASE={_odbc_value(self.database)}",
            f"UID={_odbc_value(self.user)}",
            f"PWD={_odbc_value(self.password)}",
            f"Encrypt={self.encrypt}",
        ]
        if self.trust_certificate:
            parts.append("TrustServerCertificate=yes")
        connection = pyodbc.connect(";".join(parts), timeout=self.timeout)
        return _set_query_timeout(connection, self.timeout)
