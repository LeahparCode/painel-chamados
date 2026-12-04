"""Armazenamento no Google Planilhas (Google Sheets).

Abas na mesma planilha (criadas automaticamente, com cabeçalho, se não existirem):
  - "Usuarios"   (GOOGLE_USERS_TAB)      → logins do painel (senha guardada só como hash)
  - "Instancias" (GOOGLE_INSTANCES_TAB)  → cadastro das instâncias (um painel por cliente)
  - por instância: uma aba de disparos e uma de templates. A primeira instância (Safra)
    usa as abas originais "Disparos" (GOOGLE_SHEET_TAB) e "Templates" (GOOGLE_TEMPLATES_TAB);
    as novas ganham "Disparos - <slug>" e "Templates - <slug>".

Como a planilha não gera ID nem data de modificação sozinha, o servidor:
  - cria um ID único para cada linha (coluna "ID");
  - grava "AtualizadoEm" a cada criação/alteração.

As colunas são localizadas pelo NOME do cabeçalho (linha 1), então a ordem pode ser
alterada à vontade. Só não apague/renomeie a coluna "ID".
Linhas digitadas à mão sem ID recebem um ID automaticamente na próxima leitura.
"""
import os
import json
import uuid
import threading
import unicodedata
import logging

from .base import (FIELDS, TEMPLATE_FIELDS, USER_FIELDS, INSTANCE_FIELDS, StoreError, clean_record,
                   clean_template, clean_user, clean_instance, now_iso)

log = logging.getLogger("storage.sheets")

HEADERS = [h for _, h in FIELDS]
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]


def _norm(text) -> str:
    txt = unicodedata.normalize("NFD", str(text or "")).encode("ascii", "ignore").decode()
    return " ".join(txt.lower().split())


def _col_letter(n: int) -> str:
    out = ""
    while n:
        n, r = divmod(n - 1, 26)
        out = chr(65 + r) + out
    return out


def new_id(prefix: str = "rec") -> str:
    return prefix + uuid.uuid4().hex[:14]


CONTA_SERVICO = ""  # e-mail da conta de serviço (preenchido ao conectar), usado nas mensagens de erro


def _api_error(e):
    log.warning("Erro Google Sheets: %s", e)
    status = getattr(e, "code", None) or getattr(getattr(e, "response", None), "status_code", None)
    texto = str(e).lower()
    if "storagequotaexceeded" in texto or "storage quota" in texto:
        return StoreError("O Google Drive do dono da planilha está sem espaço, então nada pode ser gravado. "
                          "Libere espaço no Drive (ou aumente o plano) e tente de novo.", 507)
    if status == 403 or "does not have permission" in texto:
        quem = f" ({CONTA_SERVICO})" if CONTA_SERVICO else ""
        # o Google também responde "sem permissão" quando o Drive do dono está lotado
        return StoreError(
            "A planilha não deixou o painel gravar. Confira: "
            "1) se o Google Drive do dono da planilha tem espaço livre; "
            f"2) em Compartilhar, a conta de serviço{quem} precisa estar como Editor; "
            "3) em Dados → Proteger páginas e intervalos, a aba não pode estar protegida contra ela.", 403)
    if status == 429:
        return StoreError("O Google limitou o acesso à planilha por alguns segundos. Tente de novo em instantes.", 503)
    return StoreError(f"Google Sheets: {e}", 502)


class SheetTable:
    """Uma aba da planilha tratada como tabela (cabeçalho na linha 1)."""

    def __init__(self, worksheet, fields, clean, id_prefix="rec", sort_key="atualizadoEm"):
        self.ws = worksheet
        self.fields = fields
        self.clean = clean
        self.id_prefix = id_prefix
        self.sort_key = sort_key
        self.key_by_header = {_norm(h): k for k, h in fields}
        self.lock = threading.RLock()
        self.cols = {}  # chave → índice da coluna (1-based)

    # ---------- cabeçalho ----------
    def ensure_headers(self, header=None):
        """Mapeia colunas pelo nome e cria as que faltarem (à direita).
        É chamado antes de cada operação, então reordenar colunas na planilha é seguro."""
        with self.lock:
            if header is None:
                header = self.ws.row_values(1)
            cols, missing = {}, []
            for idx, name in enumerate(header, start=1):
                key = self.key_by_header.get(_norm(name))
                if key and key not in cols:
                    cols[key] = idx
            for key, title in self.fields:
                if key not in cols:
                    missing.append((key, title))
            if missing:
                start = len(header) + 1
                end = start + len(missing) - 1
                if end > self.ws.col_count:
                    self.ws.add_cols(end - self.ws.col_count)
                for offset, (key, _) in enumerate(missing):
                    cols[key] = start + offset
                rng = f"{_col_letter(start)}1:{_col_letter(end)}1"
                self.ws.update([[t for _, t in missing]], rng, value_input_option="RAW")
                log.info("Colunas criadas na aba %s: %s", getattr(self.ws, "title", "?"), ", ".join(t for _, t in missing))
            self.cols = cols

    # ---------- utilidades ----------
    def _read_rows(self):
        from gspread.utils import ValueRenderOption, DateTimeOption
        return self.ws.get_values(
            value_render_option=ValueRenderOption.unformatted,
            date_time_render_option=DateTimeOption.formatted_string,
        )

    def _row_to_record(self, row):
        rec = {key: (row[col - 1] if col - 1 < len(row) else "") for key, col in self.cols.items()}
        return self.clean(rec)

    def _find_row(self, rid: str) -> int:
        ids = self.ws.col_values(self.cols["id"])
        for idx, value in enumerate(ids, start=1):
            if idx > 1 and str(value).strip() == rid:
                return idx
        raise StoreError("Registro não encontrado na planilha.", 404)

    def _cell_updates(self, row: int, data: dict):
        return [
            {"range": f"{_col_letter(self.cols[k])}{row}", "values": [[v]]}
            for k, v in data.items() if k in self.cols
        ]

    # ---------- operações ----------
    def list(self):
        import gspread
        with self.lock:
            try:
                rows = self._read_rows()
                self.ensure_headers([str(c) for c in rows[0]] if rows else [])
            except gspread.exceptions.APIError as e:
                raise _api_error(e)
            records, fixes = [], []
            for idx, row in enumerate(rows[1:], start=2):
                if not any(str(c).strip() for c in row):
                    continue
                rec = self._row_to_record(row)
                if not rec["id"]:
                    rec["id"] = new_id(self.id_prefix)
                    fixes.append({"range": f"{_col_letter(self.cols['id'])}{idx}", "values": [[rec["id"]]]})
                records.append(rec)
            if fixes:
                try:
                    self.ws.batch_update(fixes, value_input_option="RAW")
                    log.info("IDs gerados para %d linha(s) sem ID.", len(fixes))
                except gspread.exceptions.APIError as e:
                    log.warning("Não consegui gravar IDs novos: %s", e)
        records.sort(key=lambda r: r.get(self.sort_key) or "", reverse=True)
        return records

    def create(self, data: dict):
        import gspread
        rec = self.clean({**data, "id": new_id(self.id_prefix), "atualizadoEm": now_iso()})
        with self.lock:
            try:
                self.ensure_headers()
                row = [""] * max(self.cols.values())
                for key, col in self.cols.items():
                    row[col - 1] = rec.get(key, "")
                self.ws.append_row(row, value_input_option="RAW", table_range="A1")
            except gspread.exceptions.APIError as e:
                raise _api_error(e)
        return rec

    def create_many(self, items):
        """Grava várias linhas numa única chamada à API (importações)."""
        import gspread
        recs = [self.clean({**d, "id": new_id(self.id_prefix), "atualizadoEm": now_iso()}) for d in items]
        if not recs:
            return []
        with self.lock:
            try:
                self.ensure_headers()
                width = max(self.cols.values())
                rows = []
                for rec in recs:
                    row = [""] * width
                    for key, col in self.cols.items():
                        row[col - 1] = rec.get(key, "")
                    rows.append(row)
                self.ws.append_rows(rows, value_input_option="RAW", table_range="A1")
            except gspread.exceptions.APIError as e:
                raise _api_error(e)
        return recs

    def update_many(self, items):
        """Atualiza vários registros [(id, patch), ...] com uma leitura e uma gravação."""
        import gspread
        if not items:
            return 0
        with self.lock:
            try:
                self.ensure_headers()
                ids = self.ws.col_values(self.cols["id"])
                linha = {str(v).strip(): i for i, v in enumerate(ids, start=1) if i > 1}
                dados, n = [], 0
                for rid, patch in items:
                    row = linha.get(rid)
                    if not row:
                        continue
                    patch = {**{k: v for k, v in patch.items() if k != "id"}, "atualizadoEm": now_iso()}
                    dados.extend(self._cell_updates(row, patch))
                    n += 1
                if dados:
                    self.ws.batch_update(dados, value_input_option="RAW")
            except gspread.exceptions.APIError as e:
                raise _api_error(e)
        return n

    def update(self, rid: str, patch: dict):
        import gspread
        patch = {k: v for k, v in patch.items() if k != "id"}
        patch["atualizadoEm"] = now_iso()
        with self.lock:
            try:
                self.ensure_headers()
                row = self._find_row(rid)
                self.ws.batch_update(self._cell_updates(row, patch), value_input_option="RAW")
            except gspread.exceptions.APIError as e:
                raise _api_error(e)
        return {"id": rid, **patch}

    def delete(self, rid: str):
        import gspread
        with self.lock:
            try:
                self.ensure_headers()
                self.ws.delete_rows(self._find_row(rid))
            except gspread.exceptions.APIError as e:
                raise _api_error(e)

    def delete_many(self, ids):
        """Exclui várias linhas de uma vez. Linhas vizinhas viram um só intervalo e tudo vai
        numa única requisição à planilha (de baixo para cima, para os números de linha não mudarem)."""
        import gspread
        alvo = {str(i).strip() for i in ids if str(i).strip()}
        if not alvo:
            return 0
        with self.lock:
            try:
                self.ensure_headers()
                col = self.ws.col_values(self.cols["id"])
                linhas = sorted((i for i, v in enumerate(col, start=1) if i > 1 and str(v).strip() in alvo), reverse=True)
                if not linhas:
                    return 0
                faixas = []  # [(inicio, fim)] inclusivos, de baixo para cima
                for ln in linhas:
                    if faixas and faixas[-1][0] - 1 == ln:
                        faixas[-1] = (ln, faixas[-1][1])
                    else:
                        faixas.append((ln, ln))
                planilha = getattr(self.ws, "spreadsheet", None)
                if planilha is not None and hasattr(planilha, "batch_update"):
                    planilha.batch_update({"requests": [
                        {"deleteDimension": {"range": {"sheetId": self.ws.id, "dimension": "ROWS",
                                                       "startIndex": ini - 1, "endIndex": fim}}}
                        for ini, fim in faixas
                    ]})
                else:
                    for ini, fim in faixas:
                        self.ws.delete_rows(ini, fim)
                return len(linhas)
            except gspread.exceptions.APIError as e:
                raise _api_error(e)


class ScopedStore:
    """Disparos e templates de UMA instância (cada instância tem as suas abas)."""

    def __init__(self, disparos: SheetTable, templates_table):
        self.disparos = disparos
        self._templates = templates_table  # função que devolve a tabela (aba criada sob demanda)

    @property
    def templates(self) -> SheetTable:
        return self._templates()

    # ---------- disparos ----------
    def list_records(self):
        return self.disparos.list()

    def create(self, data: dict):
        return self.disparos.create(data)

    def create_many(self, items):
        return self.disparos.create_many(items)

    def update_many(self, items):
        return self.disparos.update_many(items)

    def update(self, rid: str, patch: dict):
        return self.disparos.update(rid, patch)

    def delete(self, rid: str):
        self.disparos.delete(rid)

    def delete_many(self, ids):
        return self.disparos.delete_many(ids)

    # ---------- templates ----------
    def list_templates(self):
        return self.templates.list()

    def create_template(self, data: dict):
        return self.templates.create(data)

    def create_templates(self, items):
        """Vários templates numa única gravação (importação de frases)."""
        return self.templates.create_many(items)

    def update_template(self, tid: str, patch: dict):
        return self.templates.update(tid, patch)

    def delete_template(self, tid: str):
        self.templates.delete(tid)


class SheetsStore:
    """Planilha inteira: usuários, cadastro de instâncias e as abas de cada instância.

    `tab(titulo, colunas)` devolve a aba com esse nome, criando-a se não existir.
    """
    name = "sheets"
    snapshot_ttl = 10.0
    supports_instances = True

    def __init__(self, tab, *, disparos_tab="Disparos", templates_tab="Templates",
                 users_tab="Usuarios", instances_tab="Instancias"):
        self._tab = tab
        self.default_tabs = {"disparos": disparos_tab, "templates": templates_tab}
        self._names = {"users": users_tab, "instances": instances_tab}
        self._tables = {}
        self._tables_lock = threading.Lock()

    def _table(self, title, fields, clean, prefix) -> SheetTable:
        with self._tables_lock:
            if title not in self._tables:
                self._tables[title] = SheetTable(self._tab(title, len(fields)), fields, clean, prefix)
            return self._tables[title]

    # ---------- criação ----------
    @classmethod
    def from_env(cls):
        import gspread
        global CONTA_SERVICO

        sheet_id = (os.getenv("GOOGLE_SHEET_ID") or "").strip()
        if not sheet_id:
            raise RuntimeError("Configure GOOGLE_SHEET_ID (o ID que aparece na URL da planilha).")

        raw = (os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON") or "").strip()
        path = (os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE") or "").strip()
        if raw:
            try:
                info = json.loads(raw)
            except ValueError as e:
                raise RuntimeError(f"GOOGLE_SERVICE_ACCOUNT_JSON não é um JSON válido: {e}")
            gc = gspread.service_account_from_dict(info, scopes=SCOPES)
        elif path:
            gc = gspread.service_account(filename=path, scopes=SCOPES)
        else:
            raise RuntimeError("Configure GOOGLE_SERVICE_ACCOUNT_JSON com o conteúdo da chave da conta de serviço.")

        # e-mail da conta de serviço: aparece nas mensagens de erro de permissão
        # (no gspread 6 as credenciais ficam em gc.http_client.auth)
        creds = getattr(getattr(gc, "http_client", None), "auth", None) or getattr(gc, "auth", None)
        CONTA_SERVICO = str((info.get("client_email") if raw else "") or getattr(creds, "service_account_email", "") or "")
        try:
            sh = gc.open_by_key(sheet_id)
        except gspread.exceptions.APIError as e:
            raise RuntimeError(
                "Não consegui abrir a planilha. Confira o GOOGLE_SHEET_ID e se ela foi "
                f"compartilhada (Editor) com o e-mail da conta de serviço. Detalhe: {e}"
            )

        def tab(title, cols):
            try:
                return sh.worksheet(title)
            except gspread.exceptions.WorksheetNotFound:
                log.info("Aba %r não existe; criando.", title)
                return sh.add_worksheet(title=title, rows=1000, cols=max(cols, 1))

        store = cls(
            tab,
            disparos_tab=os.getenv("GOOGLE_SHEET_TAB", "Disparos"),
            templates_tab=os.getenv("GOOGLE_TEMPLATES_TAB", "Templates"),
            users_tab=os.getenv("GOOGLE_USERS_TAB", "Usuarios"),
            instances_tab=os.getenv("GOOGLE_INSTANCES_TAB", "Instancias"),
        )
        store.users.ensure_headers()  # valida o acesso à planilha logo na subida
        return store

    # ---------- instâncias ----------
    def scope(self, inst: dict) -> ScopedStore:
        """Abas da instância (as do Safra são as originais: "Disparos" e "Templates")."""
        aba_d = inst.get("abaDisparos") or self.default_tabs["disparos"]
        aba_t = inst.get("abaTemplates") or self.default_tabs["templates"]
        return ScopedStore(
            self._table(aba_d, FIELDS, clean_record, "rec"),
            lambda: self._table(aba_t, TEMPLATE_FIELDS, clean_template, "tpl"),
        )

    def prepare_instance_tabs(self, inst: dict):
        """Cria as abas de uma instância nova, já com cabeçalho."""
        sc = self.scope(inst)
        sc.disparos.ensure_headers()
        sc.templates.ensure_headers()

    @property
    def instances(self) -> SheetTable:
        return self._table(self._names["instances"], INSTANCE_FIELDS, clean_instance, "ins")

    def list_instances(self):
        items = self.instances.list()
        items.sort(key=lambda i: i.get("criadoEm") or "")
        return items

    def create_instance(self, data: dict):
        return self.instances.create(data)

    def update_instance(self, iid: str, patch: dict):
        return self.instances.update(iid, patch)

    def delete_instance(self, iid: str):
        self.instances.delete(iid)

    # ---------- usuários ----------
    @property
    def users(self) -> SheetTable:
        return self._table(self._names["users"], USER_FIELDS, clean_user, "usr")

    def list_users(self):
        return self.users.list()

    def create_user(self, data: dict):
        return self.users.create(data)

    def update_user(self, uid: str, patch: dict):
        return self.users.update(uid, patch)

    def delete_user(self, uid: str):
        self.users.delete(uid)
