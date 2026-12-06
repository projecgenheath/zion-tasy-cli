#!/usr/bin/env python3
"""zion.py - CLI para o Zion/Tasy 5.04 sem navegador.

Uso:
  python3 zion.py login                       # pede/grava credenciais e testa login + perfil
  python3 zion.py logout                      # apaga credenciais salvas
  python3 zion.py whoami                      # mostra só o usuário salvo
  python3 zion.py fila [--status N] [--exames] [--resumo] [--de] [--ate] [--json]
  python3 zion.py listar ATENDIMENTO [--de] [--ate] [--json]
  python3 zion.py digitacao ATENDIMENTO [--dry-run] [--desde STATUS] [--de] [--ate]
  # Hora da solicitação = campo DT_PRESCRICAO (dd/mm/aaaa HH:MM, America/Sao_Paulo)
  python3 zion.py ler ATENDIMENTO              # valores salvos dos exames em Digitação
  python3 zion.py resultado AT --exame NA+=134.9 [--exame ...] [--dry-run] [--forcar] [--com-historico]
  python3 zion.py gaso AT --na 134.9 --k 4.37 --ica 1.08 --cl 105.7 [--glu --lac --ph ...] [--dry-run] [--forcar] [--hgb-hct-max]
  (nunca libera; após salvar relê via build e compara os campos gravados)
  (se o atendimento tiver HC e gaso, HGB/HCT = maior valor das duas tiras, igual nos dois;
   lote digitar unifica sozinho; hemo/gaso avulsos avisam se o outro já estiver salvo;
   --hgb-hct-max relê o outro e grava o maior nos dois, só status 30, nunca liberado)
  python3 zion.py historico AT [--exame CREA] [--dias 90] [--notas 1] [--json]   # só leitura; etapa 3
  (resultado/hemo/gaso NÃO comparam com o histórico após salvar; --com-historico liga.
   --sem-historico é aceito e não faz nada. Conferência: historico / lote conferir)
  python3 zion.py db-login --cpf CPF --password-stdin [--serv-sol 2517530] [--otp COD]
  python3 zion.py db-buscar AT [--chave X] [--pedido N] [--json]   # só leitura
  python3 zion.py db-anexar AT [--exame TOXG] [--dry-run] [--substituir]
  (laudo do DB Diagnósticos: UM PDF POR EXAME, anexado sem liberar)
  Sorologias / exames externos NÃO são digitados (vão p/ outro lab).
  Testes rápidos (TRTOXO, HIV, TRS, …) continuam normais. sorologia ≠ teste rápido.
  TRTOXO=NR propaga p/ Anticorpos IgG + IgM (campo principal sem opções).

Credenciais: na 1ª vez o CLI pede usuário e senha (getpass) e grava em
~/.config/zion-cli/credentials.json (Windows: %APPDATA%\\zion-cli\\), permissão 600.
Precedência: flags/env (ZION_USER, ZION_PASSWORD) > arquivo salvo > prompt.
Sessão: session.json no mesmo diretório de config; renova/reloga sozinho.
Senha nunca é impressa.
"""
import argparse, contextlib, copy, difflib, getpass, json, os, re, subprocess, sys, time, datetime as dt
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests

# ---------- perfil de tempo opcional (ZION_TIMING=1): soma por serviço, impresso no fim (stderr) ----------
_TIMING = {}


def _timing_hook(r, *a, **k):
    try:
        path = r.request.path_url.split("?")[0]
        path = path.split("/service/", 1)[-1] if "/service/" in path else path
        t = _TIMING.setdefault(path, [0, 0.0, 0.0])
        e = r.elapsed.total_seconds(); t[0] += 1; t[1] += e; t[2] = max(t[2], e)
    except Exception:
        pass
    return r


def _timing_report():
    if not _TIMING:
        return
    tot = sum(v[1] for v in _TIMING.values()); n = sum(v[0] for v in _TIMING.values())
    sys.stderr.write(f"\n[ZION_TIMING] {n} requisições HTTP, {tot:.1f}s somados (servidor+rede)\n")
    for k, (c, sm, mx) in sorted(_TIMING.items(), key=lambda kv: -kv[1][1])[:15]:
        sys.stderr.write(f"  {sm:6.2f}s  {c:4d}x  méd {sm / c:.2f}s  máx {mx:.2f}s  {k}\n")

DEFAULT_URL = "https://sbsj.zion-srv.com"
DEFAULT_PROFILE = "HMMCC - Laboratório - Biomédico"
DEFAULT_SETOR = "HMMCC - Serv. Laboratório Análises Clínicas"
SCOPE = "WTASY"


def _load_env_files():
    """Carrega .env.example e .env com setdefault (env do processo ganha)."""
    here = os.path.dirname(os.path.abspath(__file__))
    vals = {}
    for name in (".env.example", ".env"):
        fp = os.path.join(here, name)
        if not os.path.exists(fp):
            continue
        for line in open(fp, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip().strip('"').strip("'")
            if v:
                vals[k.strip()] = v
    for k, v in vals.items():
        os.environ.setdefault(k, v)


_load_env_files()


def config_dir():
    """Diretório de config por usuário (fora do repositório). ZION_CONFIG_DIR sobrescreve (testes)."""
    override = os.environ.get("ZION_CONFIG_DIR")
    if override:
        return os.path.abspath(override)
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "zion-cli")
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(xdg, "zion-cli")


def creds_path():
    return os.path.join(config_dir(), "credentials.json")


def session_path():
    return os.path.join(config_dir(), "session.json")


def _is_tty():
    try:
        return sys.stdin.isatty() and sys.stderr.isatty()
    except Exception:
        return False


def read_creds():
    path = creds_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_creds(data):
    d = config_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    path = creds_path()
    payload = {k: v for k, v in data.items() if v not in (None, "")}
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    try:
        os.chmod(path, 0o600)
        os.chmod(d, 0o700)
    except OSError:
        pass


def delete_creds():
    path = creds_path()
    if os.path.exists(path):
        os.remove(path)
    # sessão antiga do mesmo usuário não deve sobreviver ao logout
    for p in (session_path(), os.path.join(os.path.dirname(os.path.abspath(__file__)), ".session.json")):
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


def _prompt_username(default=""):
    hint = f" [{default}]" if default else ""
    while True:
        try:
            u = input(f"Usuário do Zion{hint}: ").strip()
        except EOFError:
            sys.exit("Usuário obrigatório (entrada encerrada).")
        if not u:
            u = default
        if u:
            return u
        print("Usuário obrigatório.", file=sys.stderr)


def _prompt_password(username):
    try:
        pw = getpass.getpass(f"Senha do Zion para {username}: ")
    except EOFError:
        sys.exit("Senha obrigatória (entrada encerrada).")
    if not pw:
        sys.exit("Senha vazia.")
    return pw


def resolve_auth(force_prompt=False, cli_user=None):
    """Resolve (username, password, source, meta).

    Precedência user/senha: CLI/--user e env > arquivo salvo > prompt.
    force_prompt (comando login): pede de novo se não houver env/flag; env ainda ganha
    (modo não-interativo para IAs).
    meta traz url/profile/setor já resolvidos (env > arquivo > defaults).
    """
    saved = read_creds()
    env_user = (cli_user or os.environ.get("ZION_USER") or "").strip()
    env_pw = os.environ.get("ZION_PASSWORD") or ""

    url = (os.environ.get("ZION_URL") or saved.get("url") or DEFAULT_URL).rstrip("/")
    profile = (os.environ.get("ZION_PROFILE") or saved.get("profile") or DEFAULT_PROFILE).strip()
    setor = (os.environ.get("ZION_SETOR") or saved.get("setor") or DEFAULT_SETOR).strip()
    meta = {"url": url, "profile": profile, "setor": setor}

    if env_user and env_pw:
        return env_user, env_pw, "env", meta

    if force_prompt:
        if not _is_tty() and not (env_user or env_pw or saved):
            sys.exit(
                "Sem terminal interativo. Defina ZION_USER e ZION_PASSWORD "
                "(ou rode `python3 zion.py login` num terminal)."
            )
        default_user = env_user or saved.get("username") or ""
        user = env_user or (_prompt_username(default_user) if _is_tty() else default_user)
        if not user:
            sys.exit("Falta ZION_USER (ou rode login num terminal).")
        pw = env_pw or (_prompt_password(user) if _is_tty() else "")
        if not pw:
            sys.exit("Falta ZION_PASSWORD (ou rode login num terminal).")
        return user, pw, "prompt", meta

    if env_user and not env_pw:
        # usuário via env, senha do arquivo do mesmo usuário ou prompt
        if saved.get("username") == env_user and saved.get("password"):
            return env_user, saved["password"], "file", meta
        if _is_tty():
            return env_user, _prompt_password(env_user), "prompt", meta
        sys.exit("Falta ZION_PASSWORD.")

    if not force_prompt and saved.get("username") and saved.get("password"):
        return saved["username"], saved["password"], "file", meta

    if _is_tty():
        user = _prompt_username(saved.get("username") or env_user or "")
        pw = _prompt_password(user)
        return user, pw, "prompt", meta

    sys.exit(
        "Credenciais não encontradas. Rode `python3 zion.py login` (pede usuário e senha) "
        "ou defina ZION_USER e ZION_PASSWORD no ambiente."
    )


def apply_runtime_config(meta, username=None):
    """Atualiza HOST/API/USER/PERFIL/SETOR/SESSION_FILE a partir do meta resolvido."""
    global HOST, API, USER, PERFIL_NOME, SETOR_NOME, SESSION_FILE
    HOST = (meta.get("url") or DEFAULT_URL).rstrip("/")
    API = HOST + "/TasyAppServer/resources"
    if username:
        USER = username
    PERFIL_NOME = meta.get("profile") or DEFAULT_PROFILE
    SETOR_NOME = meta.get("setor") or DEFAULT_SETOR
    SESSION_FILE = session_path()
    # migra sessão antiga ao lado do script, se existir e a nova ainda não
    old = os.path.join(HERE, ".session.json")
    if not os.path.exists(SESSION_FILE) and os.path.exists(old):
        try:
            os.makedirs(config_dir(), mode=0o700, exist_ok=True)
            os.rename(old, SESSION_FILE)
            try:
                os.chmod(SESSION_FILE, 0o600)
            except OSError:
                pass
        except OSError:
            SESSION_FILE = old  # fallback


# Valores iniciais (podem ser sobrescritos em apply_runtime_config / login)
HOST = (os.environ.get("ZION_URL") or DEFAULT_URL).rstrip("/")
API = HOST + "/TasyAppServer/resources"
USER = (os.environ.get("ZION_USER") or "").strip()
PERFIL_NOME = (os.environ.get("ZION_PROFILE") or DEFAULT_PROFILE).strip()
SETOR_NOME = (os.environ.get("ZION_SETOR") or DEFAULT_SETOR).strip()
HERE = os.path.dirname(os.path.realpath(__file__))   # realpath: symlink em ~/bin aponta para a pasta do repo
SESSION_FILE = session_path()
try:
    TPL = json.load(open(os.path.join(HERE, "templates.json"), encoding="utf-8"))
except FileNotFoundError:
    sys.exit(f"ERRO: templates.json não encontrado em {HERE}. Use o zion.py DENTRO da pasta do repositório "
             "(git clone/git pull de github.com/projecgenheath/zion-tasy-cli), ou um symlink para ele; "
             "não copie só o zion.py.")
TZ = dt.timezone(dt.timedelta(hours=-3))
STATUS = {10: "Prescrições / Pendente coleta", 20: "Material Coletado", 25: "Em Análise",
          26: "Interfaceamento/Fase Analítica", 30: "Digitação do Resultado",
          35: "Resultado Aprovado (Laudado)", 40: "Exame Liberado", 45: "Entrega do exame"}
LIBERADO_STATUS = 40  # Exame Liberado (pós-analítica, IE_RESULT_STAGES)
# fase -> (master, child, campo de etapa)
PHASES = {
    10: ("428260_master", "428461_child", "IE_COLLECT_STAGES", "Pré-analítica"),
    20: ("428260_master", "428461_child", "IE_COLLECT_STAGES", "Pré-analítica"),
    25: ("428260_master", "428461_child", "IE_COLLECT_STAGES", "Pré-analítica"),
    26: ("456352_master", "459320_child", "IE_ANALYSIS_STAGES", "Analítica"),
    30: ("498026_master", "691864_child", "IE_RESULT_STAGES", "Pós-analítica"),
}
NEXT = {10: 20, 20: 25, 25: 26, 26: 30}
SENSITIVE = ("authorization", "crsftoken", "cookie")


def log(*a):
    print(*a, file=sys.stderr, flush=True)


class Zion:
    def __init__(self, verbose=False, cli_user=None):
        self.cli_user = cli_user
        self.s = requests.Session()
        if os.environ.get("ZION_TIMING"):
            self.s.hooks["response"].append(_timing_hook)
        self.s.headers.update({
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json;charset=UTF-8",
            "Origin": HOST, "Referer": HOST + "/",
            "Locale-Customization": "all", "Developer-Mode": "false",
            "tasyBackendVersion": "dev",
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) zion-cli/1.0",
        })
        self.feat = {"Feature-Code": "722", "Active-Feature-Code": "722", "Feature-Route": "corlabf3"}
        self.sess = {}
        self.verbose = verbose
        self.ncalls = 0

    # ---------- sessão ----------
    def _save(self):
        d = os.path.dirname(SESSION_FILE)
        if d:
            os.makedirs(d, mode=0o700, exist_ok=True)
        # escrita atômica (tmp + rename): processos em paralelo nunca leem arquivo pela metade
        tmp = f"{SESSION_FILE}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.sess, f)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, SESSION_FILE)

    @contextlib.contextmanager
    def _sess_lock(self):
        """Trava entre processos (comandos em lote) para renovar/logar uma vez só."""
        d = os.path.dirname(SESSION_FILE)
        if d:
            os.makedirs(d, mode=0o700, exist_ok=True)
        f = open(SESSION_FILE + ".lock", "a+")
        try:
            try:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX)
            except ImportError:
                pass
            yield
        finally:
            f.close()

    def _reload_if_newer(self):
        """Se outro processo já renovou/logou, usa a sessão gravada em disco em vez de renovar de novo."""
        try:
            disk = json.load(open(SESSION_FILE))
        except Exception:
            return False
        if disk.get("access_token") and disk.get("access_token") != self.sess.get("access_token") \
                and disk.get("access_exp", 0) >= self.sess.get("access_exp", 0):
            self.sess = disk; self._apply()
            return True
        return False

    def _apply(self):
        self.s.headers["Authorization"] = "Bearer " + self.sess["access_token"]
        if self.sess.get("xsrf"):
            self.s.headers["crsfToken"] = self.sess["xsrf"]
        # Origin/Referer podem mudar se a URL veio do arquivo de credenciais
        self.s.headers["Origin"] = HOST
        self.s.headers["Referer"] = HOST + "/"
        for c in self.sess.get("cookies", []):
            self.s.cookies.set(c["name"], c["value"], domain=c.get("domain"), path=c.get("path", "/"))

    def _store_tokens(self, r):
        d = r.json()
        now = time.time()
        self.sess.update({
            "access_token": d["access_token"], "refresh_token": d.get("refresh_token", self.sess.get("refresh_token")),
            "access_exp": now + int(d.get("expires_in", 10)) * 60,
            "refresh_exp": now + int(d.get("refresh_expires", 1440)) * 60,
        })
        if r.headers.get("xsrf-token"):
            self.sess["xsrf"] = r.headers["xsrf-token"]
        self._apply()
        self.sess["cookies"] = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path} for c in self.s.cookies]

    def _pick_perfil(self, u, wanted):
        profiles = u.get("profiles") or []
        perfil = next((p for p in profiles if p.get("nmPerfil") == wanted), None)
        if perfil:
            return perfil, wanted
        if len(profiles) == 1:
            only = profiles[0]
            nome = only.get("nmPerfil") or wanted
            log(f"Perfil '{wanted}' não encontrado; usando o único disponível: {nome}")
            return only, nome
        nomes = [p.get("nmPerfil") for p in profiles if p.get("nmPerfil")]
        if _is_tty() and nomes:
            print("Perfis disponíveis:", file=sys.stderr)
            for i, n in enumerate(nomes, 1):
                print(f"  {i}) {n}", file=sys.stderr)
            while True:
                try:
                    raw = input("Escolha o número (ou digite o nome exato): ").strip()
                except EOFError:
                    break
                if raw.isdigit() and 1 <= int(raw) <= len(nomes):
                    nome = nomes[int(raw) - 1]
                    return next(p for p in profiles if p.get("nmPerfil") == nome), nome
                hit = next((p for p in profiles if p.get("nmPerfil") == raw), None)
                if hit:
                    return hit, raw
                print("Opção inválida.", file=sys.stderr)
        lista = ", ".join(nomes) if nomes else "(nenhum)"
        sys.exit(f"Perfil não encontrado: {wanted}. Disponíveis: {lista}")

    def login(self, force_prompt=False, save_creds=True):
        global USER, PERFIL_NOME, SETOR_NOME, HOST, API
        user, pw, source, meta = resolve_auth(force_prompt=force_prompt, cli_user=self.cli_user)
        apply_runtime_config(meta, username=user)
        self.s.headers["Origin"] = HOST
        self.s.headers["Referer"] = HOST + "/"

        self.s.cookies.clear(); self.s.headers.pop("Authorization", None); self.s.headers.pop("crsfToken", None)
        self.sess = {}
        body = {"username": user, "password": pw, "computerName": None, "osUsername": None, "scope": SCOPE,
                "timezone": "America/Sao_Paulo", "ipMachine": None, "sessionUnlock": False}
        r = self.s.post(API + "/public/security/oauth", json=body, timeout=30)
        if r.status_code != 200:
            try:
                msg = r.json().get("message")
            except Exception:
                msg = r.text[:200]
            # senha salva desatualizada → pede de novo e grava
            if source == "file" and _is_tty() and not force_prompt:
                log(f"Login com credenciais salvas falhou (HTTP {r.status_code}). Pedindo de novo…")
                return self.login(force_prompt=True, save_creds=True)
            msg = str(msg or "").replace(pw, "***") if pw else msg
            sys.exit(f"Login falhou (HTTP {r.status_code}): {msg}")

        self._store_tokens(r)
        u = self.s.get(API + "/user/data", timeout=30).json()
        perfil, perfil_nome = self._pick_perfil(u, PERFIL_NOME)
        PERFIL_NOME = perfil_nome
        if u.get("cdPerfil") != perfil["cdPerfil"]:
            r = self.s.post(API + "/user/profile", json={"profile": perfil["cdPerfil"], "changingProfile": True}, timeout=30)
            r.raise_for_status()
            u = r.json() if r.content else self.s.get(API + "/user/data", timeout=30).json()
        setor = next((s for c in u.get("classificationSectors", []) for s in c.get("sectors", []) if s.get("nmSetor") == SETOR_NOME), None)
        if not setor:
            # tenta o setor atual do usuário; se houver só um, usa
            setores = [s for c in u.get("classificationSectors", []) for s in c.get("sectors", [])]
            if len(setores) == 1:
                setor = setores[0]
                SETOR_NOME = setor.get("nmSetor") or SETOR_NOME
                log(f"Setor padrão não encontrado; usando o único disponível: {SETOR_NOME}")
        self.sess.update({"cdPerfil": u.get("cdPerfil"), "cdSetor": u.get("cdSetorAtendimento"),
                          "nmUsuario": u.get("nmUsuario"), "cdEstab": u.get("cdEstabelecimento"),
                          "setor_esperado": setor and setor["cdSetor"]})
        if u.get("cdPerfil") != perfil["cdPerfil"]:
            sys.exit(f"Não consegui trocar para o perfil {PERFIL_NOME} (atual {u.get('cdPerfil')})")
        if setor and u.get("cdSetorAtendimento") != setor["cdSetor"]:
            log(f"AVISO: setor atual {u.get('cdSetorAtendimento')} != {SETOR_NOME} ({setor['cdSetor']})")
        self.sess["cookies"] = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path} for c in self.s.cookies]
        self._save()

        if save_creds:
            # grava sempre após login ok (env ou prompt) para próximos usos
            prev = read_creds()
            write_creds({
                "username": user,
                "password": pw,
                "url": HOST,
                "profile": PERFIL_NOME,
                "setor": SETOR_NOME,
                **{k: v for k, v in prev.items() if k not in ("username", "password", "url", "profile", "setor")},
            })
            if source != "file":
                log(f"Credenciais salvas em {creds_path()}")

        log(f"Login OK: {u.get('nmPessoaFisica')} ({u.get('nmUsuario')}), perfil {u.get('cdPerfil')} {PERFIL_NOME}, setor {u.get('cdSetorAtendimento')}")
        return u

    def refresh(self):
        r = self.s.post(API + "/public/security/oauth/refresh",
                        json={"refreshToken": self.sess["refresh_token"], "accessToken": self.sess["access_token"]}, timeout=30)
        if r.status_code != 200:
            return False
        self._store_tokens(r); self._save()
        return True

    def ensure(self):
        apply_runtime_config({
            "url": HOST, "profile": PERFIL_NOME, "setor": SETOR_NOME,
        }, username=USER or None)
        # se há credenciais/env, aplica URL/user delas antes de reusar sessão
        saved = read_creds()
        meta = {
            "url": (os.environ.get("ZION_URL") or saved.get("url") or HOST).rstrip("/"),
            "profile": (os.environ.get("ZION_PROFILE") or saved.get("profile") or PERFIL_NOME).strip(),
            "setor": (os.environ.get("ZION_SETOR") or saved.get("setor") or SETOR_NOME).strip(),
        }
        apply_runtime_config(meta, username=(os.environ.get("ZION_USER") or saved.get("username") or USER or None))

        if not self.sess and os.path.exists(SESSION_FILE):
            try:
                self.sess = json.load(open(SESSION_FILE)); self._apply()
            except Exception:
                self.sess = {}
        now = time.time()
        precisa = (not self.sess or now > self.sess.get("refresh_exp", 0) - 60
                   or now > self.sess.get("access_exp", 0) - 60)
        if not precisa:
            return
        # sessão salva vencida: renova (ou loga) sob trava, para comandos em paralelo não logarem cada um
        with self._sess_lock():
            self._reload_if_newer()
            now = time.time()
            if not self.sess or now > self.sess.get("refresh_exp", 0) - 60:
                return self.login()
            if now > self.sess.get("access_exp", 0) - 60 and not self.refresh():
                return self.login()

    # ---------- chamadas ----------
    def post(self, path, body, feature=True, _retry=True, feat=None):
        self.ensure()
        h = (dict(feat) if feat else dict(self.feat)) if feature else {}
        self.ncalls += 1
        r = self.s.post(API + "/service/" + path, json=body, headers=h, timeout=90)
        if r.status_code in (401, 403) and _retry:
            with self._sess_lock():
                if not self._reload_if_newer() and not self.refresh():
                    self.login()
            return self.post(path, body, feature, _retry=False, feat=feat)
        if r.status_code != 200:
            raise RuntimeError(f"{path}: HTTP {r.status_code} {r.text[:300]}")
        if r.headers.get("xsrf-token") and r.headers["xsrf-token"] != self.sess.get("xsrf"):
            self.sess["xsrf"] = r.headers["xsrf-token"]; self.s.headers["crsfToken"] = self.sess["xsrf"]; self._save()
        return r.json() if r.content else None

    def datasource(self, body):
        d = self.post("WCPanelDataProvider/getDataSource", [body])
        return (d or {}).get("dados", {}).get("linhasResultSet", [])


# ---------- montagem de corpos ----------
def date_range(days=4, ini=None, fim=None):
    """Janela Instant da API. Padrão: últimos `days` dias (00:00 → 23:59 America/Sao_Paulo).
    Se ini/fim forem datetime, usa esses limites (também em TZ)."""
    today = dt.datetime.now(TZ).date()
    if ini is None:
        ini = dt.datetime.combine(today - dt.timedelta(days=days), dt.time(0, 0, 0), TZ)
    if fim is None:
        fim = dt.datetime.combine(today, dt.time(23, 59, 59), TZ)
    f = lambda x: {"@class": "java.time.Instant", "type": "INSTANT",
                   "value": x.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")}
    return f(ini), f(fim)


def instant_to_local(v):
    """Converte Instant/dict/str do servidor → datetime em America/Sao_Paulo, ou None."""
    if v is None:
        return None
    if isinstance(v, dt.datetime):
        return v.astimezone(TZ) if v.tzinfo else v.replace(tzinfo=TZ)
    if isinstance(v, dict):
        val = v.get("value") or v.get("dados") or v.get("valor")
        if not val:
            return None
        v = val
    if not isinstance(v, str) or not v.strip():
        return None
    s = v.strip().replace("Z", "+00:00")
    try:
        d = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(TZ)


def row_dt_prescr(row):
    """Hora da solicitação/prescrição = campo DT_PRESCRICAO da API (fila master/liberados)."""
    if not isinstance(row, dict):
        return None
    return instant_to_local(row.get("DT_PRESCRICAO"))


def fmt_dt_prescr(row, fmt="%d/%m/%Y %H:%M"):
    d = row_dt_prescr(row)
    return d.strftime(fmt) if d else "?"


def filter_rows_by_prescr(rows, ini=None, fim=None):
    """Filtra pela DT_PRESCRICAO (hora da solicitação). Sem ini/fim, devolve a lista intacta."""
    if ini is None and fim is None:
        return list(rows)
    out = []
    for r in rows:
        d = row_dt_prescr(r)
        if d is None:
            continue
        if ini is not None and d < ini:
            continue
        if fim is not None and d > fim:
            continue
        out.append(r)
    return out


def sort_rows_by_prescr(rows):
    epoch = dt.datetime(1970, 1, 1, tzinfo=TZ)
    return sorted(rows, key=lambda r: row_dt_prescr(r) or epoch)


def resolve_de_ate(de=None, ate=None, default_days=None):
    """Interpreta --de/--ate. Se ambos omitidos e default_days for int, usa últimos N dias.
    Se só um for passado, completa o outro com início/fim do dia (ou agora)."""
    agora = dt.datetime.now(TZ)
    ini = fim = None
    if de:
        ini = parse_dt_arg(de, fim_do_dia=False)
        if " " not in de.strip():
            ini = ini.replace(hour=0, minute=0, second=0)
    if ate:
        fim = parse_dt_arg(ate, fim_do_dia=True)
    if ini is None and fim is None and default_days is not None:
        today = agora.date()
        ini = dt.datetime.combine(today - dt.timedelta(days=default_days), dt.time(0, 0, 0), TZ)
        fim = dt.datetime.combine(today, dt.time(23, 59, 59), TZ)
    elif ini is None and fim is not None:
        ini = fim.replace(hour=0, minute=0, second=0)
    elif fim is None and ini is not None:
        fim = agora if ini.date() == agora.date() else ini.replace(hour=23, minute=59, second=59)
    return ini, fim


def _set_filter(p, atend, status, stage_field, ini, fim):
    p["DT_INICIAL"], p["DT_FINAL"] = copy.deepcopy(ini), copy.deepcopy(fim)
    p["NR_ATENDIMENTO"] = atend
    p[stage_field] = status


def master_body(phase, atend, ini=None, fim=None):
    mk, _, sf, _ = PHASES[phase]
    b = copy.deepcopy(TPL[mk])
    ini_i, fim_i = date_range(ini=ini, fim=fim)
    p = b["parameters"]
    _set_filter(p, atend, phase, sf, ini_i, fim_i); p["IE_STATUS_ATEND"] = phase
    if "filterValues" in b:
        _set_filter(b["filterValues"], atend, phase, sf, ini_i, fim_i)
    return b


def to_request_value(v):
    if isinstance(v, dict) and v.get("tipo") == "INSTANT":
        val = v["value"]
        if val.endswith("Z") and "." not in val:
            val = val[:-1] + ".000Z"
        return {"@class": "java.time.Instant", "type": "INSTANT", "value": val}
    return v


def child_body(phase, atend, row, ini=None, fim=None):
    _, ck, sf, _ = PHASES[phase]
    b = copy.deepcopy(TPL[ck])
    ini_i, fim_i = date_range(ini=ini, fim=fim)
    p = b["parameters"]
    _set_filter(p["PARENT_FILTER_PARAMS"], atend, phase, sf, ini_i, fim_i)
    p["IE_STATUS_ATEND"] = phase
    p["DT_INICIAL"], p["DT_FINAL"] = ini_i, fim_i
    p["PENDING_PRESCRIPTION_VALUES"] = {k: to_request_value(v) for k, v in row.items()}
    return b


def collect(z, atend, phases=(10, 20, 25, 26, 30), ini=None, fim=None):
    """Retorna lista de amostras: dict(fase, row, exames). Filtra por DT_PRESCRICAO se ini/fim."""
    out = []
    for ph in phases:
        rows = filter_rows_by_prescr(
            sort_rows_by_prescr(z.datasource(master_body(ph, atend, ini=ini, fim=fim))),
            ini, fim)
        for row in rows:
            ex = z.datasource(child_body(ph, atend, row, ini=ini, fim=fim))
            out.append({"fase": ph, "row": row, "exames": ex})
    return out


# ---------- sequência de "Alterar status" ----------
def H(v): return {"tipo": "HashMap", "valor": v}


def plan_sample(z, amostra, cur, target=30):
    row, ex = amostra["row"], amostra["exames"]
    nr = row["NR_PRESCRICAO"]; amos = row["NR_SEQ_AMOSTRA"]; pf = str(row.get("CD_PESSOA_FISICA"))
    seqs = [e["NR_SEQ_PRESCR"] for e in ex]
    if not seqs:
        return []
    lst = ",".join(map(str, seqs)); dsql = f" and c.nr_sequencia in ({lst})"
    sqlitem = "".join(f"{s} " for s in seqs)
    user = z.sess.get("nmUsuario") or USER
    steps = []
    while cur in NEXT and cur < target:
        nxt = NEXT[cur]; sn = str(nxt)
        R = lambda p, b, w=True: steps.append((cur, nxt, p, b, w))
        if cur != 26:
            R("MatrixServices/isActive", [], False)
        R("CorLabF3/executaProcedurePadrao28710", [H({"NR_PRESCRICAO_P": nr})])
        R("CorLabF3/executeFunction", [{"tipo": "String", "valor": "GET_STATUS_DESCRIPTION"}, H({"VL_DOMINIO_P": sn})], False)
        R("CorLabF3/executaProcedurePadrao33538", [H({"NR_PRESCRICAO_P": nr, "CD_PESSAO_FISICA_P": pf})])
        if cur == 10:
            R("CorLabF3/executaProcedurePadrao28842", [H({
                "NR_PRESCRICAO_P": nr, "NR_SEQ_PRESCR_P": seqs[0], "NR_SEQ_PROCED_P": lst,
                "NR_SEQ_PRESCR_PROC_MAT_P": amos, "IE_STATUS_ATEND_P": cur, "IE_CHAMADA_AMOSTRA_P": "N",
                "IE_ADM_EXAM_ADEP_P": "S", "IE_CONSISTIR_ALT_PESO_P": "N", "IE_CHAMADA_BARRAS_P": "N",
                "DS_SQL_ITEM_P": dsql, "IE_REGISTRAR_MEDIC_USO_P": "N", "DS_SQL_MATERIAL_P": "",
                "NR_SEQ_MOTIVO_ATRASO_P": ""})])
        if cur == 20:
            R("CorLabF3/executaConsultaPadraoAsHashMap690226", [H({"NR_PRESCRICAO": nr, "IE_STATUS_ATEND": cur})], False)
        if cur in (10, 20):
            R("CorLabF3/executaProcedurePadrao55029", [H({"NR_PRESCRICAO_P": nr, "DS_RESTRICAO_P": dsql, "NM_USUARIO_P": user})])
        lab = ("CorLabF3/labUpdateStageSample", [H({"NR_PRESCRICAO_P": nr, "IE_STATUS_ATEND_P": nxt if cur == 26 else sn,
                                                   "NR_SEQ_AMOSTRA_P": amos, "SQL_ITEM_P": sqlitem, "NM_USUARIO_P": user})])
        pard = ("CorLabF3/executePardiniIntegration", [{"tipo": "Integer", "valor": nr}, {"tipo": "Integer", "valor": sn}])
        if cur == 26:   # analítica: labUpdateStageSample antes do Pardini
            R(*lab); R(*pard)
        else:
            R(*pard)
            R("CorLabF3/executeProcedure", [{"tipo": "String", "valor": "UPDATE_LAST_DOSE_MEDIC"}, H({
                "NR_PRESCRICAO_P": nr, "IE_STATUS_ATUAL_P": cur, "IE_STATUS_P": sn, "DS_SQL_ITEM_P": dsql,
                "IE_UTILIZACAO_P": "D"})])
            R(*lab)
        cur = nxt
    return steps


def check_response(path, resp):
    """Bloqueia quando a tela abriria um diálogo/consistência que não sabemos tratar."""
    if not isinstance(resp, dict):
        return
    v = lambda k: (resp.get(k) or {}).get("valor") if isinstance(resp.get(k), dict) else resp.get(k)
    # QT_EXAME_SUSP_P conta itens suspensos da PRESCRIÇÃO inteira. Esses itens não aparecem na fila de
    # Exames Pendentes (só movemos linhas que a própria fila trouxe), e o navegador segue normalmente sem
    # diálogo (conferido no 809603, prescr 5808623 com QT_EXAME_SUSP_P=1). Então só avisa e continua.
    if path.endswith("28710") and str(v("QT_EXAME_SUSP_P") or "0") != "0":
        print(f"  (aviso: prescrição tem {v('QT_EXAME_SUSP_P')} exame(s) suspenso(s) fora da fila - igual ao navegador, segue)")
    if path.endswith("33538") and v("DS_EXAMES_MEST_P"):
        raise RuntimeError("33538 pediu data da menstruação (DS_EXAMES_MEST_P) - parei")
    if path.endswith("28842") and v("DS_MENSAGEM_P"):
        raise RuntimeError(f"28842 mensagem: {v('DS_MENSAGEM_P')} - parei")
    # HAR 808887 (amostra 1167258, COOD/GP-TIP): com IE_GERAR_AMOSTRA=S a tela não abre diálogo nem gera
    # amostra; segue a mesma sequência (55029, Pardini, UPDATE_LAST_DOSE_MEDIC, labUpdateStageSample).
    if path.endswith("690226") and resp.get("IE_GERAR_AMOSTRA") == "S":
        print("  (690226 IE_GERAR_AMOSTRA=S - igual ao navegador: segue sem gerar amostra)")
    if path.endswith("690226") and resp.get("IE_GERAR_AMOSTRA") not in (None, "N", "S"):
        raise RuntimeError(f"690226 IE_GERAR_AMOSTRA={resp.get('IE_GERAR_AMOSTRA')} (fluxo não mapeado) - parei")


def fmt_sample(a):
    r = a["row"]
    exs = ", ".join(f"{e.get('NR_SEQ_PRESCR')}:{e.get('CD_EXAME') or e.get('DS_PROCEDIMENTO')}[{e.get('IE_STATUS_ATEND')}]" for e in a["exames"])
    return (f"  prescr {r.get('NR_PRESCRICAO')} amostra {r.get('NR_SEQ_AMOSTRA')}"
            f" | {fmt_dt_prescr(r)} | ({len(a['exames'])} exames): {exs}")


def cmd_fila(z, status=None, exames=False, atend_only=False, de=None, ate=None, as_json=False):
    """Fila geral (sem número de atendimento): pendentes por etapa.
    Hora exibida/filtrada = DT_PRESCRICAO (solicitação). Padrão: últimos 4 dias."""
    ini, fim = resolve_de_ate(de, ate, default_days=4)
    if not as_json:
        print("EXAMES PENDENTES (fila por etapa) — NÃO é conferência de liberados.")
        print("Para auditar resultados já liberados (status 40), use: python3 zion.py conferir")
        print(f"Hora da solicitação = DT_PRESCRICAO | filtro: "
              f"{ini.strftime('%d/%m/%Y %H:%M')} → {fim.strftime('%d/%m/%Y %H:%M')} (America/Sao_Paulo)\n")
    phases = [status] if status else list(PHASES)
    tot_at = set()
    payload = {"campo_hora": "DT_PRESCRICAO", "periodo": {"de": ini.isoformat(), "ate": fim.isoformat()},
               "etapas": []}
    for ph in phases:
        rows = filter_rows_by_prescr(
            sort_rows_by_prescr(z.datasource(master_body(ph, None, ini=ini, fim=fim))),
            ini, fim)
        ats = {}
        for r in rows:
            ats.setdefault(r.get("NR_ATENDIMENTO"), []).append(r)
        tot_at.update(ats)
        etapa = {"status": ph, "nome": STATUS[ph], "fase": PHASES[ph][3],
                 "atendimentos": len(ats), "amostras": len(rows), "itens": []}
        if not as_json:
            print(f"[{PHASES[ph][3]}] status {ph} {STATUS[ph]}: {len(ats)} atendimento(s), {len(rows)} amostra(s)")
        if atend_only and not as_json:
            payload["etapas"].append(etapa)
            continue
        # ordena atendimentos pela menor DT_PRESCRICAO das amostras
        def _at_key(item):
            at, rs = item
            return min((row_dt_prescr(r) or dt.datetime(1970, 1, 1, tzinfo=TZ)) for r in rs)
        for at, rs in sorted(ats.items(), key=_at_key):
            rs = sort_rows_by_prescr(rs)
            r = rs[0]
            item = {
                "atendimento": at,
                "dt_prescricao": fmt_dt_prescr(r),
                "dt_prescricao_iso": (row_dt_prescr(r).isoformat() if row_dt_prescr(r) else None),
                "setor": r.get("DS_SETOR_ATUAL"),
                "leito": str(r.get("LEITO_ATUAL") or "").strip(),
                "prescricoes": [],
            }
            if not as_json and not atend_only:
                print(f"  AT {at} | {fmt_dt_prescr(r)} | {r.get('NM_PESSOA_FISICA')} | "
                      f"{r.get('DS_SETOR_ATUAL')} | leito {str(r.get('LEITO_ATUAL') or '').strip()}")
            if exames or as_json:
                for row in rs:
                    ex = z.datasource(child_body(ph, None, row, ini=ini, fim=fim))
                    if not as_json and exames:
                        print("  " + fmt_sample({"row": row, "exames": ex}))
                    item["prescricoes"].append({
                        "prescricao": row.get("NR_PRESCRICAO"),
                        "amostra": row.get("NR_SEQ_AMOSTRA"),
                        "dt_prescricao": fmt_dt_prescr(row),
                        "dt_prescricao_iso": (row_dt_prescr(row).isoformat() if row_dt_prescr(row) else None),
                        "exames": [{"seq": e.get("NR_SEQ_PRESCR"),
                                    "sigla": e.get("CD_EXAME") or e.get("DS_PROCEDIMENTO"),
                                    "status": e.get("IE_STATUS_ATEND")} for e in ex],
                    })
            # sem --exames ainda listamos o atendimento no JSON
            if as_json or not atend_only:
                # omit patient name from JSON for safety? User said public repo no patient data;
                # runtime JSON to stdout is OK for operators. Keep name out of JSON to be safer for IAs piping.
                etapa["itens"].append(item)
        payload["etapas"].append(etapa)
    if as_json:
        payload["total_atendimentos"] = len(tot_at)
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return payload
    print(f"Total: {len(tot_at)} atendimento(s) distintos (um atendimento pode estar em mais de uma etapa).")


def cmd_listar(z, atend, de=None, ate=None, as_json=False):
    ini, fim = resolve_de_ate(de, ate, default_days=4)
    if not as_json:
        print("EXAMES PENDENTES do atendimento — NÃO é conferência de liberados.")
        print("Para auditar resultados já liberados (status 40), use: python3 zion.py conferir")
        print(f"Hora da solicitação = DT_PRESCRICAO | filtro: "
              f"{ini.strftime('%d/%m/%Y %H:%M')} → {fim.strftime('%d/%m/%Y %H:%M')} (America/Sao_Paulo)\n")
    data = collect(z, atend, ini=ini, fim=fim)
    if data and not as_json:
        r = data[0]["row"]
        print(f"Atendimento {atend}: {r.get('NM_PESSOA_FISICA')} | {r.get('DS_SETOR_ATUAL')} | "
              f"leito {str(r.get('LEITO_ATUAL') or '').strip()}")
    payload = {"campo_hora": "DT_PRESCRICAO", "atendimento": atend,
               "periodo": {"de": ini.isoformat(), "ate": fim.isoformat()}, "etapas": []}
    for ph in PHASES:
        items = [a for a in data if a["fase"] == ph]
        items = sorted(items, key=lambda a: row_dt_prescr(a["row"]) or dt.datetime(1970, 1, 1, tzinfo=TZ))
        etapa = {"status": ph, "nome": STATUS[ph], "amostras": len(items),
                 "linhas": sum(len(a["exames"]) for a in items), "itens": []}
        if not as_json:
            print(f"[{PHASES[ph][3]}] status {ph} {STATUS[ph]}: {len(items)} amostra(s), "
                  f"{sum(len(a['exames']) for a in items)} linha(s)")
        for a in items:
            if not as_json:
                print(fmt_sample(a))
            r = a["row"]
            etapa["itens"].append({
                "prescricao": r.get("NR_PRESCRICAO"),
                "amostra": r.get("NR_SEQ_AMOSTRA"),
                "dt_prescricao": fmt_dt_prescr(r),
                "dt_prescricao_iso": (row_dt_prescr(r).isoformat() if row_dt_prescr(r) else None),
                "exames": [{"seq": e.get("NR_SEQ_PRESCR"),
                            "sigla": e.get("CD_EXAME") or e.get("DS_PROCEDIMENTO"),
                            "status": e.get("IE_STATUS_ATEND")} for e in a["exames"]],
            })
        payload["etapas"].append(etapa)
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return payload
    if not data:
        print("Nenhuma linha encontrada no período.")
    return data


def cmd_digitacao(z, atend, dry, desde=None, de=None, ate=None):
    ini, fim = resolve_de_ate(de, ate, default_days=4)
    print("EXAMES PENDENTES → Digitação do Resultado — NÃO é conferência de liberados.")
    print("Para auditar resultados já liberados (status 40), use: python3 zion.py conferir")
    print(f"Hora da solicitação = DT_PRESCRICAO | filtro: "
          f"{ini.strftime('%d/%m/%Y %H:%M')} → {fim.strftime('%d/%m/%Y %H:%M')} (America/Sao_Paulo)\n")
    data = collect(z, atend, ini=ini, fim=fim)
    todo = [a for a in data if a["fase"] < 30]
    if desde is not None:
        if not dry:
            sys.exit("--desde só pode ser usado com --dry-run")
        todo = [dict(a, fase=desde) for a in data]
        print(f"(simulação: tratando as {len(todo)} amostra(s) como se estivessem em status {desde})")
    if not todo:
        print(f"Nada a fazer: {sum(len(a['exames']) for a in data)} linha(s) já em Digitação (30)." if data else "Nenhuma linha encontrada.")
        return
    n = 0
    for a in sorted(todo, key=lambda a: (a["fase"], row_dt_prescr(a["row"]) or dt.datetime(1970, 1, 1, tzinfo=TZ))):
        steps = plan_sample(z, a, a["fase"])
        print(f"\n== amostra {a['row']['NR_SEQ_AMOSTRA']} prescr {a['row']['NR_PRESCRICAO']}"
              f" | {fmt_dt_prescr(a['row'])} : {a['fase']} -> 30 ({len(steps)} requisições)")
        for cur, nxt, path, body, writes in steps:
            n += 1
            tag = "GRAVA" if writes else "leitura"
            if dry:
                print(f"POST {API}/service/{path}  [{cur}->{nxt}] ({tag})")
                print("     headers: Feature-Code=722 Active-Feature-Code=722 Feature-Route=corlabf3 Authorization=<oculto> crsfToken=<oculto>")
                print("     body: " + json.dumps(body, ensure_ascii=False))
                continue
            resp = z.post(path, body)
            check_response(path, resp)
            print(f"  ok {path} [{cur}->{nxt}]")
    print(f"\nTotal: {n} requisições {'(dry-run, nada enviado)' if dry else 'executadas'}")
    if not dry:
        final = collect(z, atend)
        print("\nConferência pós-analítica:")
        for a in final:
            if a["fase"] == 30: print(fmt_sample(a))


# ---------- digitação de resultados (WResultEntry) ----------
TREE_OBJ = 687486
TREE_ACTION = "CorLabF3.MontarArvoreResultadoAction"
# label da gasometria -> (opção CLI, siglas de bioquímica equivalentes)
GASO_FIELDS = [("pH", "ph", []), ("PCO2", "pco2", []), ("pO2", "po2", []), ("HCO3", "hco3", []),
               ("BE", "be", []), ("Sat O2", "so2", []), ("HB", "hb", []), ("Hct", "hct", []),
               ("NA++", "na", ["NA+", "NA"]), ("K+", "k", ["K+", "K"]), ("iCA++", "ica", ["CAI", "CAIO"]),
               ("CL-", "cl", ["CL", "CL-"]), ("Gli", "glu", ["GLI", "GLIC", "GLICO"]), ("LAC", "lac", ["LAC", "LACT", "LACTATO"])]
GASO_FIELDS += [("BIL", "bil", [])]
GASO_SIGLAS = ("GASO", "GASA", "GASV", "GAS")
# opção CLI -> slugs possíveis do nmExame do subexame da gasometria (GASV/GASA/...)
GASO_SLUGS = {"ph": ["ph"], "pco2": ["pco2"], "po2": ["po2"], "hco3": ["hco3"], "be": ["be"],
              "so2": ["sato2", "so2", "sat02"], "hb": ["hb", "hgb"], "hct": ["hct", "ht"],
              "na": ["na", "nat"], "k": ["k"], "ica": ["cai", "ica", "caionico"], "cl": ["cl"],
              "glu": ["gli", "glu", "glic", "glicose"], "lac": ["lac", "lactato"], "bil": ["bil", "bili"]}


def S(v): return {"tipo": "String", "valor": v}
def I(v): return {"tipo": "Integer", "valor": v}
def M(v): return {"tipo": "Map", "valor": v}


def norm_inst(x):
    """Converte instantes vindos do servidor para o formato que a tela envia."""
    if isinstance(x, dict):
        if x.get("@class") == "java.time.Instant" or (x.get("tipo") == "INSTANT" and ("value" in x or "dados" in x)):
            v = x.get("value", x.get("dados"))
            if v.endswith("Z") and "." not in v: v = v[:-1] + ".000Z"
            return {"@class": "java.time.Instant", "type": "INSTANT", "value": v}
        return {k: norm_inst(v) for k, v in x.items()}
    if isinstance(x, list): return [norm_inst(v) for v in x]
    return x


def parse_val(txt):
    t = str(txt).strip().replace(",", ".")
    f = float(t)
    dec = len(t.split(".")[1]) if "." in t else 0
    return f, dec, t


def fmt_br(f, dec): return f"{f:.{dec}f}".replace(".", ",")


class Resultado:
    """Uma 'tela' de digitação para uma prescrição."""
    def __init__(self, z, atend, nr_presc, write):
        self.z, self.atend, self.nr, self.write = z, atend, nr_presc, write
        self.items = []; self.nodes = {}; self.groups = []

    def filtro(self, seq_res, seq_proc):
        m = copy.deepcopy(TPL["resultado_filtro"]); ini, fim = date_range(3)
        m.update(NR_SEQUENCIA_PROC=seq_proc, NR_SEQ_RESULTADO=seq_res, NR_ATENDIMENTO=self.atend)
        f = m["DS_FILTRO_RESULTADO"]; f["DT_INICIAL"], f["DT_FINAL"] = ini, fim; f["NR_ATENDIMENTO"] = self.atend
        return m

    def ativar(self):
        d = self.z.post("CorLabF3/ativarExameLabResultItemAsHashMap", [H({"NR_PRESCRICAO": self.nr, "IE_GERAR_RESULT_PRESCR": False,
                        "IE_INTEG_CURVA_AMOSTRA": "N", "NR_SEQ_GRUPO_EXAME": 0})])
        self.items = (d or {}).get("dados", [])
        return self.items

    def tree(self, level, parent, filt):
        d = self.z.post("WJTreeNew/carregarWJTreeNew", [S(TREE_ACTION), I(TREE_OBJ), I(level), M(parent), M(filt), M({})])
        return [n["sqlProjection"] for n in (d or {}).get("dados", [])]

    def abrir(self):
        """Monta grupos e nós da prescrição. Pula chamadas só de UI (obterPropriedades,
        árvore sem filtro, executeQuery no fim) cujos retornos o CLI não usa. Mantém
        a procedure 1173 no modo gravação, o ativar e a árvore filtrada."""
        z = self.z
        if self.write:   # a tela chama ao abrir a digitação (prepara laudo/resultado) - só no modo gravação
            z.post("CorLabF3/executaProcedurePadrao1173", [H({"NR_PRESCRICAO_P": self.nr, "IE_SOMENTE_AMOSTRA_P": False,
                   "IE_DIGITACAO_P": "S", "IE_GERA_LAUDO_P": "S", "IE_VINCULA_FORMATO_P": "S"})])
        self.ativar()
        if not self.items: return self
        it0 = self.items[0]
        self.seq_res = it0["NR_SEQ_RESULTADO"]
        self.filt = self.filtro(self.seq_res, it0.get("NR_SEQUENCIA", 1))
        self.groups = self.tree(1, {}, self.filt)
        for g in self.groups:
            for n in self.tree(2, g, self.filt):
                self.nodes[n["NR_SEQ_PRESCR"]] = (g, n)
        return self

    def build(self, seq_prescr):
        n = self.nodes[seq_prescr][1]
        person = {"IE_SEXO_P": n.get("IE_SEXO"), "DT_NASCIMENTO_P": norm_inst(n.get("DT_NASCIMENTO")),
                  "NR_SEQ_COR_PELE_P": n.get("NR_SEQ_COR_PELE"),
                  # a tela envia assim mesmo (altura<-QT_PESO, peso<-QT_ALTURA_CM)
                  "QT_ALTURA_P": n.get("QT_PESO"), "QT_PESO_P": n.get("QT_ALTURA_CM")}
        return self.z.post("WResultEntry/build", [H({"NR_PRESCRICAO_P": self.nr, "NR_SEQUENCIA_P": seq_prescr,
                           "PERSON_P": person, "ALLOW_NOT_ACCEPTABLE_P": True})])

    def clicar(self, seq_prescr, nr_seq_exame=None):
        """O valor vem só do build. A tela também expande a árvore e reconsulta
        itens; o CLI não usa esses retornos e eles não entram no payload."""
        return self.build(seq_prescr)

    def salvar(self, vo, seq_prescr, nr_seq_exame=None):
        """Grava, roda a consistência e relê via build. Pula o refresh de árvore
        e itens depois do save (a tela faz; o CLI só usa r, cons e o VO relido)."""
        z = self.z
        r = z.post("WResultEntry/save", [H(vo)])
        cons = z.post("CorLabF3/executeProcedure", [S("CONSISTE_APROV_FORMULA"), H({"NR_PRESCRICAO_P": self.nr, "NR_SEQ_PRESCR_P": seq_prescr})])
        b = self.build(seq_prescr)
        return r, cons, b


def main_sub(vo):
    """subExam principal (o mesmo nrSeqExame do 'exam')."""
    ex = vo["exam"]
    for s in vo["subExams"]:
        if s["nrSeqExame"] == ex["nrSeqExame"]: return s
    return None


def cur_value(vo):
    s = main_sub(vo)
    if not s: return None
    if s.get("ieFormatoResultado") in ("V", "DV"):
        q = s.get("qtResultado")
        return None if q in (None, 0, "") else float(q)
    return s.get("dsResultado") or None


def prescricoes(z, atend):
    data = collect(z, atend, phases=(30,))
    seen = []
    for a in data:
        nr = a["row"]["NR_PRESCRICAO"]
        if nr not in seen: seen.append(nr)
    return data, seen


def abrir_telas(z, atend, write):
    data, prs = prescricoes(z, atend)
    if not write and len(prs) > 1 and BUILD_WORKERS > 1:   # só leitura: abre as telas das prescrições em paralelo
        with ThreadPoolExecutor(max_workers=min(BUILD_WORKERS, len(prs))) as ex:
            telas = list(ex.map(lambda nr: Resultado(z, atend, nr, write).abrir(), prs))
    else:
        telas = [Resultado(z, atend, nr, write).abrir() for nr in prs]
    return data, [t for t in telas if t.items]


BUILD_WORKERS = int(os.environ.get("ZION_BUILD_WORKERS", "4"))


def prefetch_builds(pares):
    """Só leitura: WResultEntry/build de vários exames em paralelo (cada build é independente).
    pares = [(Resultado, seq_prescr)]. Devolve {(nr, seq): resposta}; falha individual -> ausente (o chamador refaz)."""
    pares = [(t, q) for t, q in pares if q in t.nodes]
    out = {}
    if len(pares) < 2 or BUILD_WORKERS < 2:
        return out
    with ThreadPoolExecutor(max_workers=min(BUILD_WORKERS, len(pares))) as ex:
        futs = {ex.submit(t.build, q): (t.nr, q) for t, q in pares}
        for f in as_completed(futs):
            try:
                out[futs[f]] = f.result()
            except Exception:
                pass
    return out


def cmd_ler(z, atend):
    data, telas = abrir_telas(z, atend, write=False)
    if not telas:
        print("Nenhum exame em Digitação (30) para este atendimento."); return
    pre = prefetch_builds([(t, it["NR_SEQ_PRESCR"]) for t in telas for it in t.items])
    amos = {a["row"]["NR_PRESCRICAO"]: a["row"].get("NR_SEQ_AMOSTRA") for a in data}
    for t in telas:
        print(f"== prescrição {t.nr} (resultado {t.seq_res}, amostra {amos.get(t.nr)})")
        for it in sorted(t.items, key=lambda i: i["NR_SEQ_PRESCR"]):
            seq = it["NR_SEQ_PRESCR"]
            if seq not in t.nodes:
                print(f"  {it['CD_EXAME']:<8} seq {seq}: fora da árvore de digitação"); continue
            vo = (pre.get((t.nr, seq)) or t.build(seq))["ResultVO"]
            if str(it.get("CD_EXAME", "")).upper() == HEMO_SIGLA:
                cmd_ler_hemo(t, it, vo); continue
            s = main_sub(vo); v = cur_value(vo)
            dec = (s or {}).get("qtDecimais") or 0
            vs = "-" if v is None else ((num_txt(v).replace(".", ",") if s.get("ieFormatoResultado") == "DV" else fmt_br(v, dec)) if isinstance(v, (int, float)) else v)
            subs = [x for x in vo["subExams"] if x is not s and (x.get("qtResultado") not in (None, 0) or x.get("dsResultado"))]
            extra = "; ".join(f"{x['nmExame']}={x.get('dsResultado') or x.get('qtResultado')}" for x in subs)
            print(f"  {it['CD_EXAME']:<8} seq {seq:<3} {it['NM_EXAME'].strip():<38} = {vs} {(s or {}).get('dsUnidadeMedida','')}"
                  f"  [status {vo.get('ieStatusAtend')}]" + (f"  ({extra})" if extra else ""))


def ds_payload(vo, env):
    """Reproduz o save da tela (HAR 808861/803328): subexames V/DV vão com qtResultado em TEXTO
    ("5.01", "0") e dsResultado=None; subexames D/DL vão com qtResultado=None e dsResultado como está
    ('' quando vazio). O 'exam' espelha o subexame principal. env = {nrSeqExame: float}."""
    novo = norm_inst(copy.deepcopy(vo))
    for x in novo["subExams"]:
        if x.get("ieFormatoResultado") in ("V", "DV"):
            v = env.get(x["nrSeqExame"], None if x.get("qtResultado") in (None, "") else float(x["qtResultado"]))
            x["qtResultado"] = None if v is None else num_txt(v); x["dsResultado"] = None
        elif x.get("ieFormatoResultado") == "P":   # percentual: valor vai em prResultado
            v = env.get(x["nrSeqExame"], x.get("prResultado"))
            x["prResultado"] = v; x["qtResultado"] = None; x["dsResultado"] = None
        else:
            x["qtResultado"] = None
            if x["nrSeqExame"] in env: x["dsResultado"] = env[x["nrSeqExame"]]   # lista (S) / texto (D, DL)
            if x.get("dsResultado") is None: x["dsResultado"] = ""
    m = main_sub(novo)
    if m:
        novo["exam"]["qtResultado"], novo["exam"]["dsResultado"] = m["qtResultado"], m["dsResultado"]
        if m.get("ieFormatoResultado") == "P": novo["exam"]["prResultado"] = m["prResultado"]
    return novo


def is_num(x): return x.get("ieFormatoResultado") in ("V", "DV")


def sub_val(x):
    if x.get("ieFormatoResultado") == "P":
        q = x.get("prResultado"); return None if q in (None, "") else float(q)
    if not is_num(x):
        d = x.get("dsResultado"); return d if d else None
    q = x.get("qtResultado")
    return None if q in (None, "") else float(q)


def vtxt(v): return v if isinstance(v, str) else num_txt(v)


def vdiff(a, b):
    if isinstance(a, str) or isinstance(b, str): return str(a) != str(b)
    return abs(a - b) > 1e-9


import unicodedata
def _slug(t): return "".join(c for c in unicodedata.normalize("NFD", str(t).lower()) if c.isalnum())


def _sem_acento(t):
    return "".join(c for c in unicodedata.normalize("NFD", str(t)) if unicodedata.category(c) != "Mn")


# Exames que vão para laboratório externo — NÃO digitar valor por enquanto.
# Lista editável (siglas). A trava também cobre qualquer exame cujo NOME contenha
# "Sorologia" (ignora maiúsculas/acentos). NÃO confundir com testes rápidos
# (TRTOXO, HIV, TRS, TRHCV, …), que continuam sendo digitados normalmente.
# sorologia ≠ teste rápido. Sem override (nem --forcar).
EXAMES_EXTERNOS_BLOQUEADOS = {
    "TOXG", "TOXM",           # Sorologia Toxoplasmose IgG / IgM
    "HBSAG", "HCV",           # Hepatite B Ag / Anti-HCV
    "HBCM", "HBCG", "A-HBS",  # Hepatite B Anti-HBc / anti-HBs
    "CMVG", "CMVM",           # Citomegalovírus IgG / IgM
    "RUGE", "RUME",           # Rubéola IgG / IgM
    "HIV1/2",                 # Sorologia HIV (≠ Teste Rápido HIV)
}


def exame_externo_bloqueado(it_or_cd, nm=None):
    """True se for sorologia/exame externo: recusar qualquer digitação."""
    if isinstance(it_or_cd, dict):
        cd = str(it_or_cd.get("CD_EXAME") or "").strip()
        nm = str(it_or_cd.get("NM_EXAME") or "")
    else:
        cd = str(it_or_cd or "").strip()
        nm = str(nm or "")
    if cd.upper() in {x.upper() for x in EXAMES_EXTERNOS_BLOQUEADOS}:
        return True
    if "sorologia" in _sem_acento(nm).lower():
        return True
    return False


def msg_bloqueio_externo(it):
    cd = (it.get("CD_EXAME") if isinstance(it, dict) else it) or "?"
    nm = ((it.get("NM_EXAME") if isinstance(it, dict) else "") or "").strip()
    nome = f"{cd}" + (f" ({nm})" if nm else "")
    return (f"{nome}: BLOQUEADO — sorologia/exame externo (vai para outro laboratório). "
            "Não digitar valor por enquanto. sorologia ≠ teste rápido "
            "(TRTOXO/HIV/TRS/TRHCV seguem normais). Sem override, nem com --forcar.")


# apelidos de campo -> trecho do nmExame do subexame
FIELD_ALIAS = {"abo": "tiposanguineoabo", "rh": "fatorrhd", "du": "fatordu", "ci": "coombsindireto",
               "coombsindireto": "coombsindireto", "obs": "observacao",
               # TRTOXO (Teste Rápido Toxo IgG/IgM): subcampos com opções
               "igg": "anticorposigg", "igm": "anticorposigm",
               "anticorposigg": "anticorposigg", "anticorposigm": "anticorposigm",
               "toxoigg": "anticorposigg", "toxoigm": "anticorposigm"}


def achar_sub(vo, nome):
    subs = vo["subExams"]
    seq = MULTI.get(vo["exam"].get("nrSeqExame"), {}).get(nome)
    if seq: return next((x for x in subs if x["nrSeqExame"] == seq), None)
    if str(nome).isdigit(): return next((x for x in subs if str(x["nrSeqExame"]) == nome), None)
    key = FIELD_ALIAS.get(_slug(nome), _slug(nome))
    hits = [x for x in subs if _slug(x.get("nmExame")) == key] or [x for x in subs if key in _slug(x.get("nmExame"))]
    return hits[0] if len(hits) == 1 else None


def _plus_count(txt):
    """Se txt for uma graduação em cruzes, devolve 1..4; senão None."""
    t = str(txt).strip().lower().replace(" ", "")
    if re.fullmatch(r"\+{1,4}", t):
        return len(t)
    m = re.fullmatch(r"([1-4])\+", t) or re.fullmatch(r"\+([1-4])", t)
    if m:
        return int(m.group(1))
    # "positivo+", "positivo ++", "pos +", "reagente ++"
    m = re.fullmatch(r"(?:positivo|pos|reagente)\+{1,4}", t)
    if m:
        return t.count("+")
    m = re.fullmatch(r"(?:positivo|pos|reagente)([1-4])\+", t)
    if m:
        return int(m.group(1))
    return None


def _ausente_alias(txt):
    t = str(txt).strip().lower()
    if t in ("-", "--", "---", "–", "—"):
        return True
    return _slug(t) in ("ausente", "negativo", "negativa", "neg", "nao", "naoagente", "naoreagente", "nr")


def _match_opcao(txt, ops):
    """Casa txt com uma opção da lista. Ordem: exato > alias +/- > slug > fuzzy.
    Nunca deixa '++' virar '+' (slug de '+' é vazio). Rejeita ambíguo."""
    t = str(txt).strip()
    if not t or not ops:
        return None
    # 1) texto exato (case-insensitive) — crítico para +/++/+++/++++
    ex = [o for o in ops if str(o).strip().upper() == t.upper()]
    if len(ex) == 1:
        return ex[0]
    if len(ex) > 1:
        return None
    # 2) aliases de cruzes / ausente / negativo
    nplus = _plus_count(t)
    if nplus is not None:
        target = "+" * nplus
        hit = [o for o in ops if str(o).strip() == target]
        if len(hit) == 1:
            return hit[0]
        # cilindros/cristais: "Hemáticos ++ | 4+", "Hialinos ++|4+", etc.
        hit = [o for o in ops if ("+" * nplus) in str(o) and ("+" * (nplus + 1)) not in str(o).replace("4+", "")]
        # filtrar opções cujo trecho de cruzes é exatamente nplus (antes de | ou fim)
        def _cruzes_em(o):
            m = re.search(r"(\+{1,4})", str(o))
            return len(m.group(1)) if m else None
        hit = [o for o in ops if _cruzes_em(o) == nplus]
        if len(hit) == 1:
            return hit[0]
        return None  # ambíguo ou inexistente
    if _ausente_alias(t):
        prefer = ["Ausente", "Negativo", "Negativa", "Neg.",
                  "NÃO REAGENTE", "NAO REAGENTE", "Não Reagente", "Nao Reagente"]
        for p in prefer:
            hit = [o for o in ops if str(o).strip().upper() == p.upper()]
            if len(hit) == 1:
                return hit[0]
        hit = [o for o in ops if _slug(o) in ("ausente", "negativo", "negativa",
                                              "naoreagente", "naoagente", "nr")]
        if len(hit) == 1:
            return hit[0]
        return None
    # 3) slug exato (só se o slug do input não for vazio — evita '+' casar com tudo)
    st = _slug(t)
    if st:
        hit = [o for o in ops if _slug(o) == st]
        if len(hit) == 1:
            return hit[0]
        # 4) fuzzy (ligeiramente turvo -> Ligeiramento Turvo)
        scored = sorted(
            ((difflib.SequenceMatcher(None, st, _slug(o)).ratio(), o) for o in ops),
            key=lambda x: -x[0],
        )
        scored = [(r, o) for r, o in scored if r >= 0.84]
        if scored and (len(scored) == 1 or scored[0][0] >= scored[1][0] + 0.04):
            return scored[0][1]
    return None


def valor_campo(s, txt):
    """-> (valor, dec) ou str de erro. V/DV: float; S: opção da lista; D/DL: texto livre."""
    fmt = s.get("ieFormatoResultado")
    if fmt in ("V", "DV", "P"):   # P = percentual (ex.: HT avulso), grava em prResultado
        try: f, dec, _ = parse_val(txt)
        except ValueError: return f"'{txt}' não é número"
        return f, dec
    if fmt == "S":
        ops = [o.get("CD") for o in (s.get("optionalValues") or [])]
        m = _match_opcao(txt, ops)
        if m is None:
            return f"'{txt}' inválido para {s.get('nmExame')} (opções: {' / '.join(ops)})"
        return m, 0
    if fmt in ("D", "DL"): return str(txt), 0
    return f"formato {fmt} não suportado"


# ---- EAS (URN1): pares de sedimento e aliases à prova de IA ----
# Papel "13.000/mL" -> campo simples=13, campo (x1000)=13000.
# Se a IA mandar 13000 no simples, a tela/servidor multiplica e grava 13000000.
EAS_SED_PAIRS = [
    # (slug do simples, slug do x1000, rótulo p/ log)
    ("celulasepiteliais", "celulasepiteliaisx1000", "Células epiteliais"),
    ("leucocitospiocitos", "leucocitosx1000", "Leucócitos (Piócitos)"),
    ("hemacias", "hemaciasx1000", "Hemácias"),
]
# apelidos -> slug canônico do campo (simples ou x1000)
EAS_SED_ALIAS = {
    "celulas": "celulasepiteliais",
    "celula": "celulasepiteliais",
    "celulasepiteliais": "celulasepiteliais",
    "celulasepiteliaisx1000": "celulasepiteliaisx1000",
    "epiteliais": "celulasepiteliais",
    "leucocitosml": "leucocitospiocitos",
    "leucocitospiocitos": "leucocitospiocitos",
    "leucocitosx1000": "leucocitosx1000",
    "piocitos": "leucocitospiocitos",
    "piocito": "leucocitospiocitos",
    "hemacias": "hemacias",
    "hemaciasml": "hemacias",
    "hemaciasx1000": "hemaciasx1000",
    "he": "hemacias",
}


def _eas_parse_count(txt):
    """Aceita 13, 13000, 13.000, 13.000/mL, 13,000/ml."""
    s = str(txt).strip().lower()
    s = re.sub(r"\s*/\s*(ml|µl|ul)\s*$", "", s).strip()
    s = s.replace(" ", "")
    if re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
        return float(s.replace(".", ""))
    if re.fullmatch(r"\d{1,3}(,\d{3})+", s):
        return float(s.replace(",", ""))
    return parse_val(s)[0]


def _eas_looks_numeric(txt):
    try:
        _eas_parse_count(txt)
        return True
    except Exception:
        return False


def _eas_pair_values(simple_txt=None, x1000_txt=None):
    """Devolve (simples, x1000, per_ml) normalizados a partir de qualquer lado do par."""
    per_ml = None
    if simple_txt is not None:
        v = _eas_parse_count(simple_txt)
        # >=1000 no simples = a IA mandou o /mL no campo errado
        per_ml = v if v >= 1000 else v * 1000
    if x1000_txt is not None:
        v = _eas_parse_count(x1000_txt)
        if per_ml is None:
            per_ml = v  # x1000 é sempre a contagem /mL
        else:
            # se os dois vieram, prefere o que parece /mL cheio
            if v >= 1000:
                per_ml = v
    if per_ml is None:
        raise ValueError("par de sedimento sem valor")
    per_ml = int(round(float(per_ml)))
    return per_ml / 1000.0, float(per_ml), per_ml


def _eas_sub_by_slug(vo):
    return {_slug(x.get("nmExame")): x for x in vo["subExams"]}


def _is_eas_vo(vo):
    slugs = {_slug(x.get("nmExame")) for x in vo["subExams"]}
    return "celulasepiteliais" in slugs and "celulasepiteliaisx1000" in slugs


def completar_eas(vo, campos):
    """Normaliza EAS/URN1: aliases, Leucócitos numérico->Piócitos, pares simples/x1000."""
    if not _is_eas_vo(vo):
        return campos
    by = _eas_sub_by_slug(vo)
    # remapeia chaves (inclui None? não) para slug canônico
    raw = {}
    for nome, txt in campos.items():
        if nome is None:
            raw[None] = txt
            continue
        key = _slug(nome)
        # Leucócitos (dipstick S) vs Leucócitos (Piócitos) DV:
        # número -> sedimento; +/Ausente -> fita.
        if key in ("leucocitos", "leucocito"):
            if _eas_looks_numeric(txt) and not (_plus_count(txt) or _ausente_alias(txt)):
                key = "leucocitospiocitos"
                print(f"  EAS: 'Leucócitos' numérico={txt} -> Leucócitos (Piócitos) (sedimento)")
            else:
                key = "leucocitos"  # dipstick
        else:
            key = EAS_SED_ALIAS.get(key, key)
        raw[key] = txt
    # normaliza cada par presente
    out = dict(raw)
    for simple_s, x1000_s, label in EAS_SED_PAIRS:
        if simple_s not in by or x1000_s not in by:
            continue
        if simple_s not in raw and x1000_s not in raw:
            continue
        try:
            simp, x1k, per_ml = _eas_pair_values(raw.get(simple_s), raw.get(x1000_s))
        except Exception as e:
            print(f"  EAS: par {label} inválido ({e}) - mantido como veio")
            continue
        # grava com o nmExame real p/ achar_sub casar 1:1
        out[by[simple_s]["nmExame"]] = num_txt(simp)
        out[by[x1000_s]["nmExame"]] = num_txt(x1k)
        out.pop(simple_s, None)
        out.pop(x1000_s, None)
        print(f"  EAS: {label}: {num_txt(simp)} | x1000: {num_txt(x1k)} (={per_ml}/mL ≈ {per_ml/1000:g}.000/mL)")
    # dipstick Leucócitos: se ficou como slug, troca p/ nmExame
    if "leucocitos" in out and "leucocitos" in by:
        out[by["leucocitos"]["nmExame"]] = out.pop("leucocitos")
    return out


def eas_print_readback(vo):
    """Imprime os pares de sedimento de forma legível p/ a IA se autocriticar."""
    if not _is_eas_vo(vo):
        return
    by = _eas_sub_by_slug(vo)
    for simple_s, x1000_s, label in EAS_SED_PAIRS:
        a, b = by.get(simple_s), by.get(x1000_s)
        if not a or not b:
            continue
        va, vb = sub_val(a), sub_val(b)
        if va is None and vb is None:
            continue
        try:
            per_ml = int(round(float(vb))) if vb is not None else int(round(float(va) * 1000))
        except Exception:
            per_ml = vb
        # 21000 -> 21.000/mL
        per_txt = f"{per_ml:,}".replace(",", ".") + "/mL" if isinstance(per_ml, int) else f"{per_ml}/mL"
        print(f"  {label}: {vtxt(va) if va is not None else '-'} | x1000: {vtxt(vb) if vb is not None else '-'} (={per_txt})")


def exame_campos(vo, campos):
    """campos: {nome_ou_None: txt}. Retorna {nrSeqExame: (nome, float, dec, sub)} ou str de erro."""
    subs = {x["nrSeqExame"]: x for x in vo["subExams"]}
    out = {}
    for nome, txt in campos.items():
        if nome is None:
            s = main_sub(vo)
            if not s or s.get("ieFormatoResultado") not in ("V", "DV", "P", "S"):
                return f"formato {s and s.get('ieFormatoResultado')} do campo principal; use EXAME.campo=valor (campos: " + \
                    "; ".join(f"{x['nmExame']} [{x.get('ieFormatoResultado')}]" for x in vo["subExams"]) + ")"
        else:
            s = achar_sub(vo, nome)
            if s is None:
                return f"campo '{nome}' desconhecido (campos: " + "; ".join(f"{x['nmExame']} [{x.get('ieFormatoResultado')}]" for x in vo["subExams"]) + \
                    f"; apelidos: {', '.join(FIELD_ALIAS)})"
        r = valor_campo(s, txt)
        if isinstance(r, str):
            # Campo S sem opções (ex.: TRTOXO principal): apontar os subcampos certos
            if "(opções: )" in r or "(opções:)" in r:
                alts = []
                for x in vo["subExams"]:
                    ops = [o.get("CD") for o in (x.get("optionalValues") or [])]
                    if ops and x is not s:
                        alts.append(f"{x.get('nmExame')}={' / '.join(ops)}")
                if alts:
                    # exemplo tipico TRTOXO
                    ex = ""
                    by = {_slug(x.get("nmExame")): x for x in vo["subExams"]}
                    if "anticorposigg" in by and "anticorposigm" in by:
                        ex = (" Ex.: --exame TRTOXO=NÃO REAGENTE "
                              "(aplica IgG+IgM) ou "
                              "--exame TRTOXO.IgG=NÃO REAGENTE "
                              "--exame TRTOXO.IgM=NÃO REAGENTE.")
                    r = (r + " — este campo não tem lista cadastrada; "
                         "use os subcampos: " + "; ".join(alts) + "." + ex)
            return r
        out[s["nrSeqExame"]] = (nome or s.get("nmExame"), r[0], r[1], s)
    return out



def _is_hiv_rapido_vo(vo):
    """Teste Rápido HIV 1/2: tem os subcampos Teste Rápido 1 e Teste Rápido 2."""
    slugs = {_slug(x.get("nmExame")) for x in vo.get("subExams") or []}
    return "testerapido1" in slugs and "testerapido2" in slugs


def _hiv_eh_nao_reagente(txt):
    if txt is None:
        return False
    s = _slug(txt)
    return s in ("naoreagente", "naoreagente", "nr", "nao", "negativo", "negativa", "neg") or s.startswith("naoreagente")


def _hiv_campo_key(campos, sub):
    """Acha a chave em campos que aponta para este subexame (nome livre ou slug)."""
    alvo = _slug(sub.get("nmExame"))
    for k in list(campos.keys()):
        if k is None:
            continue
        if _slug(k) == alvo or alvo in _slug(k) or _slug(k) in alvo:
            return k
    return None


def completar_hiv(it, vo, campos):
    """Teste Rápido HIV: se TR1 = NÃO REAGENTE, TR2 fica NÃO REALIZADO (mesmo que mandem NR).
    Se TR2 for omitido nesse caso, também preenche NÃO REALIZADO. Aviso claro na troca.
    Não altera quando TR1 é REAGENTE."""
    if not _is_hiv_rapido_vo(vo):
        return campos
    # só no exame HIV (teste rápido), nunca na sorologia HIV1/2
    cd = str((it or {}).get("CD_EXAME") or "").upper()
    nm = str((it or {}).get("NM_EXAME") or "")
    if exame_externo_bloqueado(it or {"CD_EXAME": cd, "NM_EXAME": nm}):
        return campos
    if "sorologia" in _sem_acento(nm).lower():
        return campos
    by = {_slug(x.get("nmExame")): x for x in vo["subExams"]}
    tr1, tr2 = by.get("testerapido1"), by.get("testerapido2")
    if not tr1 or not tr2:
        return campos
    out = dict(campos)
    k1 = _hiv_campo_key(out, tr1)
    k2 = _hiv_campo_key(out, tr2)
    # valor efetivo do TR1: o que vai ser gravado, ou o já salvo
    if k1 is not None:
        v1 = out[k1]
    else:
        v1 = sub_val(tr1)
    if not _hiv_eh_nao_reagente(v1):
        return out  # TR1 reagente ou vazio: não mexe no TR2
    alvo_tr2 = "NÃO REALIZADO"
    # garante chave legível
    key2 = k2 if k2 is not None else tr2.get("nmExame")
    atual2 = out.get(key2) if key2 in out else (out.get(k2) if k2 else None)
    if atual2 is None and k2 is None:
        # omitido: preencher
        out[key2] = alvo_tr2
        print(f"  HIV: Teste Rápido 1 = NÃO REAGENTE → Teste Rápido 2 omitido; "
              f"gravando '{alvo_tr2}' (TR2 só se faz se TR1 for REAGENTE)")
    else:
        # veio valor: só troca se não for já NÃO REALIZADO
        bruto = atual2 if atual2 is not None else out.get(k2)
        if _slug(bruto) != _slug(alvo_tr2):
            print(f"  HIV: Teste Rápido 1 = NÃO REAGENTE → Teste Rápido 2 "
                  f"'{bruto}' trocado por '{alvo_tr2}' "
                  f"(TR2 só se realiza quando TR1 é REAGENTE)")
            out[key2] = alvo_tr2
            if k2 is not None and k2 != key2:
                out.pop(k2, None)
        else:
            out[key2] = alvo_tr2
    return out


def _is_trtoxo_vo(vo):
    """Teste Rápido Toxo IgG/IgM: tem Anticorpos IgG + Anticorpos IgM."""
    slugs = {_slug(x.get("nmExame")) for x in vo.get("subExams") or []}
    return "anticorposigg" in slugs and "anticorposigm" in slugs


def completar_trtoxo(it, vo, campos):
    """TRTOXO: o campo principal ('Teste Rápido Toxo IgG/IgM') tem opções vazias no
    cadastro do Tasy. Os valores reais ficam em 'Anticorpos IgG' e 'Anticorpos IgM'
    (REAGENTE / NÃO REAGENTE).

    Se mandarem TRTOXO=NÃO REAGENTE (sem .campo), o CLI propaga o valor para IgG e IgM.
    Se IgG/IgM já vierem explícitos, não sobrescreve. Não confundir com sorologia
    TOXG/TOXM (bloqueadas — vão p/ outro lab)."""
    if not _is_trtoxo_vo(vo):
        return campos
    cd = str((it or {}).get("CD_EXAME") or "").upper()
    nm = _sem_acento(str((it or {}).get("NM_EXAME") or "")).lower()
    main = main_sub(vo)
    main_slug = _slug((main or {}).get("nmExame") or "")
    # só teste rápido toxo (TRTOXO), nunca sorologia
    if "sorologia" in nm:
        return campos
    if cd not in ("TRTOXO",) and "testerapidotoxo" not in main_slug:
        if "toxo" not in cd and "toxo" not in nm:
            return campos
        if "rapido" not in nm and "testerapidotoxo" not in main_slug:
            return campos
    by = {_slug(x.get("nmExame")): x for x in vo["subExams"]}
    igg, igm = by["anticorposigg"], by["anticorposigm"]
    out = dict(campos)

    def _key_for(sub):
        """Chave em campos que aponta p/ este subexame (via achar_sub, sem fuzzy frouxo)."""
        for nome in list(out.keys()):
            if nome is None:
                continue
            s = achar_sub(vo, nome)
            if s and s["nrSeqExame"] == sub["nrSeqExame"]:
                return nome
        return None

    valor = None
    # 1) TRTOXO=valor (chave None = campo principal)
    if None in out:
        ops_main = [o.get("CD") for o in ((main or {}).get("optionalValues") or [])] if main else []
        if not ops_main:
            valor = out.pop(None)
    # 2) TRTOXO.<nome-do-principal>=valor (só se o principal não tem opções)
    if valor is None and main is not None:
        k = _key_for(main)
        if k is not None:
            ops_main = [o.get("CD") for o in (main.get("optionalValues") or [])]
            if not ops_main:
                valor = out.pop(k)
    if valor is None:
        return out
    k_igg = _key_for(igg)
    k_igm = _key_for(igm)
    applied = []
    if k_igg is None:
        out[igg["nmExame"]] = valor
        applied.append("Anticorpos IgG")
    if k_igm is None:
        out[igm["nmExame"]] = valor
        applied.append("Anticorpos IgM")
    if applied:
        print(f"  TRTOXO: '{valor}' → {' + '.join(applied)} "
              f"(campo principal sem opções; use TRTOXO.IgG= / TRTOXO.IgM= se forem diferentes)")
    return out



# exames de vários campos: nrSeqExame do exame -> {campo: nrSeqExame do subexame}
MULTI = {575: {"total": 36503, "direta": 36504, "indireta": 36505}}   # Bilirrubina Total e Frações


def completar_bili(campos):
    if "total" in campos and "direta" in campos and "indireta" not in campos:
        t, dt, _ = parse_val(campos["total"]); d, dd, _ = parse_val(campos["direta"])
        campos["indireta"] = f"{t - d:.{max(dt, dd)}f}"
        print(f"  BILI: indireta calculada = total - direta = {campos['indireta']}")
    return campos


def parse_nasc(x):
    """Data de nascimento (date local TZ) a partir do Instant do nó/VO."""
    if isinstance(x, dict):
        v = x.get("value", x.get("dados"))
    else:
        v = x
    if not v:
        return None
    s = str(v).replace("Z", "+00:00")
    try:
        return dt.datetime.fromisoformat(s).astimezone(TZ).date()
    except ValueError:
        return None


def idade_anos(nasc):
    if not nasc:
        return None
    today = dt.datetime.now(TZ).date()
    return today.year - nasc.year - ((today.month, today.day) < (nasc.month, nasc.day))


def achar_campo_idade_crea(vo):
    """Campo de idade do layout CREA (ex.: 'Idade (Sexo Feminino > 18 anos)')."""
    hits = [x for x in vo["subExams"]
            if _slug(x.get("nmExame", "")).startswith("idade")
            and x.get("ieFormatoResultado") in ("V", "DV")]
    return hits[0] if hits else None


def achar_campo_etfg(vo):
    hits = [x for x in vo["subExams"]
            if "etfg" in _slug(x.get("nmExame", ""))
            or "taxadefiltracaoglomerular" in _slug(x.get("nmExame", ""))]
    return hits[0] if hits else None


def etfg_mdrd(crea, idade, sexo):
    """MDRD original (186). Ex.: CREA=2,71 idade=77 sexo F -> 18,1."""
    if crea is None or idade is None or crea <= 0 or idade <= 0:
        return None
    g = 186.0 * (float(crea) ** -1.154) * (float(idade) ** -0.203)
    if str(sexo or "").upper().startswith("F"):
        g *= 0.742
    return round(g + 1e-12, 1)


def completar_crea(it, vo, campos, node):
    """CREA: se o layout tem campo de idade e o paciente tem > 12 anos, preenche a idade
    (a eTFG com ieCampoCalculo=A é recalculada; o CLI também envia o MDRD, como no hemo).
    Se o usuário já passou idade ou eTFG, respeita."""
    if str(it.get("CD_EXAME", "")).upper() != "CREA":
        return campos
    idade_sub = achar_campo_idade_crea(vo)
    if not idade_sub:
        return campos
    nasc = parse_nasc((node or {}).get("DT_NASCIMENTO")) or parse_nasc(vo.get("dtNascimento"))
    anos = idade_anos(nasc)
    if anos is None or anos <= 12:
        return campos
    campos = dict(campos)
    def _user_passou(sub):
        for nome in campos:
            if nome is None:
                continue
            s = achar_sub(vo, nome)
            if s and s["nrSeqExame"] == sub["nrSeqExame"]:
                return True
        return False
    if not _user_passou(idade_sub):
        campos["idade"] = str(int(anos))
        print(f"  CREA: idade preenchida automaticamente = {int(anos)}"
              + (f" (nasc. {nasc.strftime('%d/%m/%Y')})" if nasc else ""))
    etfg_sub = achar_campo_etfg(vo)
    if etfg_sub and etfg_sub.get("ieCampoCalculo") == "A" and not _user_passou(etfg_sub):
        # creatinina: valor que vamos gravar (campo principal) ou o já salvo
        if None in campos:
            try:
                crea_val = parse_val(campos[None])[0]
            except Exception:
                crea_val = None
        else:
            crea_val = sub_val(main_sub(vo) or {})
        try:
            idade_val = parse_val(campos["idade"])[0] if "idade" in campos else float(anos)
        except Exception:
            idade_val = float(anos)
        sexo = vo.get("sexo") or (node or {}).get("IE_SEXO")
        etfg = etfg_mdrd(crea_val, idade_val, sexo)
        if etfg is not None:
            dec = etfg_sub.get("qtDecimais") or 1
            campos["etfg"] = f"{etfg:.{dec}f}"
            print(f"  CREA: eTFG calculada (MDRD) = {campos['etfg']}")
    return campos


def achar_item_digitacao(telas, chave):
    """Prefere o item em Digitação (30) quando há a mesma sigla em várias prescrições."""
    hits = []
    for t in telas:
        for it in t.items:
            if str(it.get("CD_EXAME", "")).upper() == str(chave).upper() or str(it.get("NR_SEQ_EXAME")) == str(chave):
                hits.append((t, it))
    if not hits:
        return None
    dig = [h for h in hits if h[1].get("IE_STATUS_ATEND") == 30]
    return (dig or hits)[0]


def lancar(z, atend, pedidos, dry, forcar, telas=None, dump=None):
    """pedidos: lista de (chave, campo_ou_None, texto_valor). Só lança no que existir em Digitação."""
    if telas is None:
        data, telas = abrir_telas(z, atend, write=not dry)
    grupos = {}
    for chave, campo, txt in pedidos:
        hit = achar_item_digitacao(telas, chave)
        if not hit:
            print(f"  {chave}: não existe em Digitação neste atendimento - ignorado"); continue
        g = grupos.setdefault(id(hit[1]), [chave, hit[0], hit[1], {}])
        g[3][campo] = txt
    rel = []; dumps = []
    for chave, t, it, campos in grupos.values():
        seq, nse = it["NR_SEQ_PRESCR"], it["NR_SEQ_EXAME"]
        tag = f"{it['CD_EXAME']} (prescr {t.nr} seq {seq})"
        if exame_externo_bloqueado(it):
            print(f"  {msg_bloqueio_externo(it)}")
            rel.append((tag, "bloqueado externo")); continue
        if it.get("IE_STATUS_ATEND") != 30 or seq not in t.nodes:
            print(f"  {tag}: status {it.get('IE_STATUS_ATEND')} - não está em Digitação, ignorado"); continue
        if nse in MULTI and 575 == nse: campos = completar_bili(campos)
        vo = t.clicar(seq, nse)["ResultVO"]
        node = t.nodes[seq][1] if seq in t.nodes else {}
        campos = completar_crea(it, vo, campos, node)
        campos = completar_eas(vo, campos)
        campos = completar_hiv(it, vo, campos)
        campos = completar_trtoxo(it, vo, campos)
        cs = exame_campos(vo, campos)
        if isinstance(cs, str):
            print(f"  {tag}: {cs} - não lançado"); rel.append((tag, "não suportado")); continue
        bad = [n for sq, (n, f, dec, s) in cs.items() if s.get("ieFormatoResultado") in ("V", "P") and not isinstance(f, str) and dec > (s.get("qtDecimais") or 0)]
        if bad:   # V: a tela respeita qtDecimais; DV aceita casas além de qtDecimais (TGO qd=0 gravou 20,7 pela tela)
            print(f"  {tag}: casas decimais demais para {bad} - não lançado"); rel.append((tag, "casas decimais")); continue
        conf = [(n, sub_val(s), f) for sq, (n, f, dec, s) in cs.items() if sub_val(s) not in (None, 0) and vdiff(sub_val(s), f)]
        if conf and not forcar:
            print(f"  {tag}: já tem valor diferente salvo ({'; '.join(f'{n}: {vtxt(o)} ≠ {vtxt(f)}' for n, o, f in conf)}) - não sobrescrevi (use --forcar)")
            rel.append((tag, "já tinha valor")); continue
        fora = [n for sq, (n, f, dec, s) in cs.items() if s.get("visible") is False and s.get("lineNumber") is None]
        if fora:   # ex.: TAP (formato 2524): campo principal fora do layout -> o save devolve saved=True mas grava 0
            print(f"  {tag}: AVISO: {', '.join(fora)} não está no formato de digitação da tela (visible=False, sem linha); "
                  "o servidor costuma ignorar esse campo - confira a releitura")
        env = {sq: f for sq, (n, f, dec, s) in cs.items()}
        novo = ds_payload(vo, env)
        dumps.append({"exame": it["CD_EXAME"], "payload": [H(novo)]})
        desc = ", ".join(f"{n}={vtxt(f)}" + (f" (atual {vtxt(sub_val(s))})" if sub_val(s) not in (None, 0) else "") for sq, (n, f, dec, s) in cs.items())
        if dry:
            print(f"  [dry-run] {tag}: {it['NM_EXAME'].strip()}: {desc}  -> POST WResultEntry/save (não enviado)")
            if _is_eas_vo(vo):
                # simula o que ficaria nos pares a partir do env
                sim = copy.deepcopy(vo)
                for x in sim["subExams"]:
                    if x["nrSeqExame"] in env:
                        if is_num(x):
                            x["qtResultado"] = env[x["nrSeqExame"]]
                        else:
                            x["dsResultado"] = env[x["nrSeqExame"]]
                eas_print_readback(sim)
            rel.append((tag, "dry-run")); continue
        r, cons, b = t.salvar(novo, seq, nse)
        avisos = [f"{x.get('nmExame')}: {x.get('dsResultado')} fora de {x.get('dsMinima')}-{x.get('dsMaxima')}" for x in (r or {}).get("referenceValueRecords", [])]
        if not (r or {}).get("saved"):
            print(f"  {tag}: save retornou saved={r and r.get('saved')} - VERIFICAR"); rel.append((tag, "falhou")); continue
        if (cons or {}).get("DS_CONSISTENCIA_P"):
            print(f"  {tag}: consistência: {cons['DS_CONSISTENCIA_P']}")
        lidos = {x["nrSeqExame"]: sub_val(x) for x in b["ResultVO"]["subExams"]}
        erros = [(cs[sq][0], lidos.get(sq), f) for sq, f in env.items() if lidos.get(sq) is None or vdiff(lidos[sq], f)]
        st = "ok" if not erros else "DIVERGÊNCIA: " + "; ".join(f"{n} lido {o} esperado {f}" for n, o, f in erros)
        print(f"  {tag}: salvo {desc} | releitura {st}" + (f" | aviso referência: {'; '.join(avisos)}" if avisos else ""))
        if _is_eas_vo(b["ResultVO"]):
            eas_print_readback(b["ResultVO"])
        _HIST_SALVOS.append((t, it, b["ResultVO"]))
        rel.append((tag, st))
    if dump:
        json.dump(dumps, open(dump, "w"), ensure_ascii=False, indent=1); print(f"  payloads salvos em {dump}")
    return rel


def cmd_resultado(z, atend, exames, dry, forcar, dump=None):
    pedidos = []
    for e in exames:
        if "=" not in e: sys.exit(f"--exame espera CODIGO=valor ou CODIGO.campo=valor (recebi {e!r})")
        k, v = e.split("=", 1); k = k.strip()
        campo = None
        if "." in k: k, campo = k.split(".", 1); campo = campo.strip().lower()
        pedidos.append((k.strip(), campo, v.strip()))
    lancar(z, atend, pedidos, dry, forcar, dump=dump)


# ---------- aprovar + liberar (HAR da tela: botão direito > Aprovar exame > Ok; botão direito > Liberar exame > Ok) ----------
def _cons_txt(r):
    """Texto de DS_CONSISTENCIA_P (vazio = sem consistência)."""
    c = (r or {}).get("DS_CONSISTENCIA_P") if isinstance(r, dict) else None
    if isinstance(c, dict):
        c = c.get("valor")
    return (c or "").strip() if isinstance(c, str) else (str(c) if c else "")


def _item_atual(t, seq):
    for x in t.ativar():
        if x.get("NR_SEQ_PRESCR") == seq:
            return x
    return None


def exame_tem_laudo_pdf(z, prescr, seq):
    """True se o exame tem laudo PDF anexado (RESULT_LABORATORIO, IE_FORMATO_TEXTO=3)."""
    rows = tasy_anexos(z, prescr, seq) or []
    if not rows:
        return False
    fmt = str(TASY_ANEXO.get("formato_pdf") or 3).split(".")[0]
    for r in rows:
        ie = str(r.get("IE_FORMATO_TEXTO") or "").split(".")[0]
        nome = _anexo_nome(r).lower()
        if ie == fmt or nome.endswith(".pdf") or r.get(TASY_ANEXO["campo"]):
            return True
    return True


def aprovar_liberar_um(z, t, it, dry, externo_ok=False):
    """Aprova e libera UM exame, na mesma ordem de chamadas da tela. Para no primeiro aviso/erro."""
    nr, seq, nse = t.nr, it["NR_SEQ_PRESCR"], it["NR_SEQ_EXAME"]
    tag = f"{it['CD_EXAME']} (seq {seq})"
    if exame_externo_bloqueado(it) and not externo_ok:
        print(f"  {msg_bloqueio_externo(it)}"); return "bloqueado externo"
    st0 = it.get("IE_STATUS_ATEND")
    if st0 != 30 or seq not in t.nodes:
        print(f"  {tag}: status {st0} - só libero exame em Digitação (30); ignorado"); return f"ignorado (status {st0})"
    if exame_externo_bloqueado(it) and externo_ok:
        if not exame_tem_laudo_pdf(z, nr, seq):
            print(f"  {tag}: EXTERNO com --externo-ok, mas sem laudo PDF anexado - não aprovo"); return "sem laudo anexado"
    node = t.nodes[seq][1]
    vo = t.clicar(seq, nse)["ResultVO"]
    vals = [x for x in vo.get("subExams", []) if sub_val(x) not in (None, 0, "")]
    if not vals and not (exame_externo_bloqueado(it) and externo_ok):
        print(f"  {tag}: sem resultado salvo - não aprovo"); return "sem resultado"
    desc = ("; ".join(f"{(x.get('nmExame') or '').strip()}={vtxt(sub_val(x))}" for x in vals[:4])
            if vals else "laudo PDF anexado (exame externo, sem valor digitado)")
    seq_res = it.get("NR_SEQ_RESULTADO") or t.seq_res
    formato = node.get("NR_SEQ_FORMATO") or it.get("NR_SEQ_FORMATO")
    user = z.sess.get("nmUsuario") or (USER or "")[:15]
    perfil = z.sess.get("cdPerfil")
    if not formato or not user or not perfil:
        print(f"  {tag}: faltou NR_SEQ_FORMATO/usuário/perfil - parei"); return "erro: dados incompletos"
    if dry:
        print(f"  [dry-run] {tag}: {it['NM_EXAME'].strip()} [{desc}] status 30 -> aprovaria (aprovarExame) e liberaria "
              f"(executaProcedurePadrao33275 + updateResultLaboratorio) — nada enviado")
        return "dry-run"
    # --- Aprovar exame (HAR: checagens -> 4313 -> 28570 'A' -> 113 -> 286014 -> aprovarExame 1 -> approvedReportUpdate -> aprovarExame 3 -> criarPDF)
    z.post("CorLabF3/executeQuery", [S("OBJECT_SCRIPT_GET_FLAG_RESULT_CRITICO"), H({"NR_PRESCRICAO": nr, "NR_SEQUENCIA": seq})])
    z.post("CorLabF3/executaConsultaPadraoAsHashMap237079", [H({"NR_SEQ_RESULTADO_P": seq_res, "NR_SEQ_GRUPO_P": None})])
    ok = z.post("CorLabF3/executaFunctionPadrao4313", [H({"NR_SEQ_RESULTADO_P": seq_res, "NR_SEQ_PRESCR_P": seq})])
    if (ok or {}).get("dados") != "S":
        print(f"  {tag}: verificação antes de aprovar (4313) respondeu {ok!r} - parei, nada aprovado"); return "parado antes de aprovar"
    for path, body in (("CorLabF3/executaProcedurePadrao28570", {"NR_PRESCRICAO_P": nr, "NR_SEQ_PRESCR_P": seq, "IE_OPCAO_P": "A", "CD_PERFIL_ATIVO_P": perfil}),
                       ("CorLabF3/executaProcedurePadrao113", {"NR_PRESCRICAO_P": nr, "NR_SEQ_PRESCR_P": seq})):
        c = _cons_txt(z.post(path, [H(body)]))
        if c:
            print(f"  {tag}: consistência na aprovação ({path.split('/')[-1]}): {c} - parei, nada aprovado"); return "consistência na aprovação"
    mic = z.post("CorLabF3/executaConsultaPadraoAsHashMap286014", [H({"NR_SEQ_EXAME": nse})])
    if (mic or {}).get("QT_EXIGE_MICROORG") not in (None, 0, "0"):
        print(f"  {tag}: exame exige microrganismo (QT_EXIGE_MICROORG={mic.get('QT_EXIGE_MICROORG')}) - parei, nada aprovado"); return "exige microrganismo"
    corpo = {"NR_PRESCRICAO": nr, "NR_SEQ_PRESCR": seq, "NR_SEQ_RESULTADO": seq_res, "NR_SEQ_FORMATO": formato,
             "NR_SEQ_EXAME": nse, "NM_USUARIO_APROV": user}
    r1 = z.post("CorLabF3/aprovarExame", [H(corpo), {"tipo": "int", "valor": 1}])
    if (r1 or {}).get("IE_EXAME_APROV") != "S":
        print(f"  {tag}: aprovarExame respondeu {r1!r} - parei"); return "aprovação recusada"
    z.post("CorLabF3/approvedReportUpdate", [M({"NR_PRESCRICAO": nr, "NR_SEQ_PRESCR": seq})])
    z.post("CorLabF3/aprovarExame", [H(corpo), {"tipo": "int", "valor": 3}])
    z.post("CorLabF3/criarPDF", [H({"NR_PRESCRICAO_P": nr, "NR_SEQ_PRESCR_P": seq})])
    for path, body in (("CorLabF3/generatePdfInsuranceRule", [{"tipo": "Long", "valor": nr}, {"tipo": "Long", "valor": seq}]),
                       ("CorLabF3/generatePdfService", [H({"NR_PRESCRICAO": nr})])):
        try:
            z.post(path, body)
        except Exception as e:   # geração de PDF do laudo: não decide a aprovação
            print(f"  {tag}: aviso {path.split('/')[-1]}: {e}")
    x = _item_atual(t, seq)
    st1 = (x or {}).get("IE_STATUS_ATEND")
    if st1 != 35:
        print(f"  {tag}: depois de aprovar o status ficou {st1} (esperado 35) - parei, não liberei"); return f"aprovado? status {st1}"
    print(f"  {tag}: aprovado (status 35)")
    # --- Liberar exame (HAR: GET_DT_DIGITAL_SIGNATURE -> 28570 'L' -> [Ok] -> 33275 -> updateResultLaboratorio)
    z.post("CorLabF3/executaConsultaPadraoAsHashMap237079", [H({"NR_SEQ_RESULTADO_P": seq_res, "NR_SEQ_GRUPO_P": None})])
    c = _cons_txt(z.post("CorLabF3/executaProcedurePadrao28570", [H({"NR_PRESCRICAO_P": nr, "NR_SEQ_PRESCR_P": seq, "IE_OPCAO_P": "L",
                                                                      "CD_PERFIL_ATIVO_P": perfil})]))
    if c:
        print(f"  {tag}: consistência na liberação: {c} - parei (ficou aprovado, status 35, sem liberar)"); return "aprovado, consistência na liberação"
    r3 = z.post("CorLabF3/executaProcedurePadrao33275", [H({"NR_PRESCRICAO_P": nr, "NR_SEQUENCIA_P": seq, "NM_USUARIO_P": user})])
    msgs = {k: v for k, v in (r3 or {}).items() if (v.get("valor") if isinstance(v, dict) else v)} if isinstance(r3, dict) else {}
    if msgs:
        print(f"  {tag}: liberação respondeu {msgs} - parei, confira na tela")
    z.post("CorLabF3/updateResultLaboratorio", [{"tipo": "long", "valor": nr}, {"tipo": "ArrayList", "valor": [seq]}])
    x = _item_atual(t, seq)
    st2 = (x or {}).get("IE_STATUS_ATEND")
    if st2 == LIBERADO_STATUS:
        print(f"  {tag}: LIBERADO [{desc}] | releitura status {st2} ok"); return "liberado (30 -> 40)"
    print(f"  {tag}: depois de liberar o status ficou {st2} (esperado 40) - VERIFICAR na tela"); return f"status {st2} após liberar"


def _imprimir_conferencia(x):
    """Mostra a conferência de um exame (classe, valores, referência, anteriores, PEP)."""
    print(f"  conferência {x.get('sigla')}: {x.get('classe')} — {x.get('motivo')}")
    if x.get("valores"):
        print(f"     valores: {x['valores'][:200]}")
    ref = x.get("ref") or {}
    for rot, k in (("dentro da referência", "dentro"), ("FORA da referência", "fora"),
                   ("DIVERGÊNCIA Tasy × tabela", "divergente"), ("PENDENTE", "pendente"),
                   ("qualitativo alterado", "alterado"), ("sem referência", "sem_ref"), ("nota da referência", "notas")):
        if ref.get(k):
            print(f"     {rot}: " + "; ".join(ref[k][:6]))
    for h in (x.get("historico") or [])[:4]:
        print(f"     anterior: {h}")
    if not x.get("historico") and x.get("classe") not in ("EXTERNO", "SEM_RESULTADO", "FORA_DIGITACAO", "NAO_ENCONTRADO"):
        print("     anterior: nenhum resultado anterior encontrado")
    for i in (x.get("incoerencias") or [])[:4]:
        print(f"     incoerência: {i}")
    for pp in (x.get("pep") or []):
        print(f"     PEP {pp['dt']} {pp['tipo']}: {pp['trecho'][:300]}")


def cmd_liberar(z, atend, exames, dry, pep_ok=None, dias=None, externo_ok=None):
    """Aprova e libera, um por vez, os exames pedidos (nunca 'Liberar todos').

    SEMPRE confere antes (mesma classificação do `lote conferir`, feita agora):
    referência, resultados anteriores e PEP. Só libera COERENTE e DENTRO_REFERENCIA;
    PEP_A_CONFIRMAR só com --pep-ok SIGLA (a IA atesta que leu o PEP e ele confirma).
    EXTERNO só com --externo-ok SIGLA e laudo PDF anexado (pedido explícito do usuário).
    Qualquer outra classe em qualquer exame pedido: nada é aprovado, sai com código 1.
    Testes rápidos/tipagens/Coombs nunca passam só pela referência. Sem bypass."""
    pep_ok = {str(s).upper().strip() for s in (pep_ok or [])}
    externo_ok = {str(s).upper().strip() for s in (externo_ok or [])}
    dias = dias or HIST_DIAS_PADRAO
    print(f"Tabela de referência: {_ref_fonte_txt()}")
    data, telas = abrir_telas(z, atend, write=not dry)
    if not telas:
        print("Nenhum exame em Digitação (30) para este atendimento."); return []
    rel, alvos, vistos = [], [], set()
    for chave in exames:
        hit = achar_item_digitacao(telas, chave.strip())
        if not hit:
            print(f"  {chave}: não existe neste atendimento - ignorado"); rel.append((chave, "não encontrado")); continue
        t, it = hit
        if (t.nr, it["NR_SEQ_PRESCR"]) in vistos:
            continue
        vistos.add((t.nr, it["NR_SEQ_PRESCR"]))
        alvos.append((t, it))
    # --- conferência obrigatória (fresca, só leitura) antes de aprovar qualquer coisa
    recusados = []
    if alvos:
        cds = list(dict.fromkeys(str(it.get("CD_EXAME") or "").upper() for _, it in alvos))
        print(f"Conferência obrigatória antes de liberar (referência, anteriores, PEP; {dias} dias): {', '.join(cds)}")
        conf = conferir_at(z, atend, cds, dias)
        idx = {(x.get("prescricao"), x.get("seq")): x for x in conf.get("exames", [])}
        for t, it in alvos:
            cd = str(it.get("CD_EXAME") or "").upper()
            x = idx.get((t.nr, it["NR_SEQ_PRESCR"])) or {"sigla": cd, "classe": "NAO_ENCONTRADO",
                                                         "motivo": "conferência não encontrou este exame em Digitação"}
            _imprimir_conferencia(x)
            classe = x.get("classe")
            if classe in _CLASSES_LIBERAVEIS:
                print(f"     decisão: LIBERÁVEL ({classe})")
            elif classe == "PEP_A_CONFIRMAR" and cd in pep_ok:
                print(f"     decisão: LIBERÁVEL (PEP_A_CONFIRMAR com --pep-ok {cd}: a IA atestou que leu o PEP e ele confirma)")
            elif classe == "EXTERNO" and cd in externo_ok:
                if it.get("IE_STATUS_ATEND") != 30:
                    print(f"     decisão: RECUSADO (EXTERNO com --externo-ok, mas status {it.get('IE_STATUS_ATEND')} ≠ Digitação 30)")
                    recusados.append((cd, "recusado (EXTERNO fora de Digitação)"))
                elif not exame_tem_laudo_pdf(z, t.nr, it["NR_SEQ_PRESCR"]):
                    print(f"     decisão: RECUSADO (EXTERNO com --externo-ok, mas sem laudo PDF anexado neste exame)")
                    recusados.append((cd, "recusado (EXTERNO sem laudo anexado)"))
                else:
                    print(f"     decisão: LIBERÁVEL (EXTERNO com --externo-ok {cd} e laudo PDF anexado; pedido explícito)")
            else:
                why = classe
                if classe == "PEP_A_CONFIRMAR":
                    why += (" — leia o trecho do PEP; só se confirmar o resultado, repita com --pep-ok " + cd)
                elif classe == "EXTERNO":
                    why += (f" — só libera com --externo-ok {cd} e laudo PDF anexado, e só se o usuário pediu explicitamente")
                print(f"     decisão: RECUSADO ({why})")
                recusados.append((cd, f"recusado na conferência ({classe})"))
    if recusados:
        print("  NADA aprovado/liberado: há exame(s) recusado(s) na conferência. Libere só os liberáveis, "
              "ou deixe digitado e avise o usuário.")
        rel += recusados + [(str(it["CD_EXAME"]).upper(), "não processado (outro exame recusado na conferência)")
                            for _, it in alvos if str(it["CD_EXAME"]).upper() not in {c for c, _ in recusados}]
        print("Resumo: " + "; ".join(f"{k}: {v}" for k, v in rel))
        raise SystemExit(1)
    for t, it in alvos:
        print(f"== {it['CD_EXAME']} — {it['NM_EXAME'].strip()} (prescrição {t.nr})")
        try:
            res = aprovar_liberar_um(z, t, it, dry,
                                    externo_ok=(exame_externo_bloqueado(it)
                                                and str(it.get("CD_EXAME") or "").upper() in externo_ok))
        except Exception as e:
            print(f"  {it['CD_EXAME']}: ERRO {e} - parei, não sigo para os próximos"); rel.append((it["CD_EXAME"], f"erro: {e}")); break
        rel.append((it["CD_EXAME"], res))
        if not dry and not res.startswith("liberado") and not res.startswith("ignorado") and res not in ("sem resultado", "bloqueado externo"):
            print("  parei: não sigo para os próximos exames depois de um aviso/erro"); break
    print("Resumo: " + "; ".join(f"{k}: {v}" for k, v in rel))
    return rel


def gaso_sub(vo, opt):
    for x in vo["subExams"]:
        if x["nrSeqExame"] == vo["exam"]["nrSeqExame"]: continue
        if _slug(x.get("nmExame")) in GASO_SLUGS[opt]: return x
    return None


def gaso_num(v):
    if v in (None, ""): return None
    try: return float(str(v).replace(",", "."))
    except ValueError: return str(v)


def gaso_payload(vo, env):
    """Reproduz o save da tela (HAR 800654 GASV): DV preenchido -> qtResultado texto ("7.458") e
    dsResultado None; D -> qtResultado None e dsResultado texto com vírgula ("5,13"); DL (obs) texto.
    Campos não informados ficam como vieram do build (DV já preenchido vai em texto)."""
    novo = norm_inst(copy.deepcopy(vo))
    for x in novo["subExams"]:
        sq, fmt = x["nrSeqExame"], x.get("ieFormatoResultado")
        if sq in env:
            v = env[sq]
            if fmt in ("V", "DV"): x["qtResultado"], x["dsResultado"] = num_txt(v[0]), None
            elif fmt == "DL": x["qtResultado"], x["dsResultado"] = None, v
            else: x["qtResultado"], x["dsResultado"] = None, v[1].replace(".", ",")
        elif fmt in ("V", "DV") and x.get("qtResultado") not in (None, ""):
            x["qtResultado"], x["dsResultado"] = num_txt(x["qtResultado"]), None
        elif fmt not in ("V", "DV"):
            x["qtResultado"] = None
            if x.get("dsResultado") is None: x["dsResultado"] = ""
    return novo


def gaso_lancar(t, it, vals, obs, dry, forcar, dump=None, forcar_hgb_hct=False):
    seq, nse = it["NR_SEQ_PRESCR"], it["NR_SEQ_EXAME"]
    tag = f"{it['CD_EXAME']} (prescr {t.nr} seq {seq})"
    if exame_externo_bloqueado(it):
        print(f"  {msg_bloqueio_externo(it)}"); return
    if it.get("IE_STATUS_ATEND") != 30 or seq not in t.nodes:
        print(f"  {tag}: status {it.get('IE_STATUS_ATEND')} - não está em Digitação, ignorado"); return
    vo = t.clicar(seq, nse)["ResultVO"]
    env, nomes, falt = {}, {}, []
    for opt, txt in vals.items():
        x = gaso_sub(vo, opt)
        if not x: falt.append(opt); continue
        try: f, dec, tt = parse_val(txt)
        except ValueError: print(f"  {tag}: '{txt}' não é número ({opt}) - abortado"); return
        env[x["nrSeqExame"]] = (f, tt); nomes[x["nrSeqExame"]] = x["nmExame"]
    if obs is not None:
        x = next((x for x in vo["subExams"] if "observacao" in _slug(x.get("nmExame"))), None)
        if x: env[x["nrSeqExame"]] = obs; nomes[x["nrSeqExame"]] = "Observação"
        else: falt.append("obs")
    if falt: print(f"  {tag}: campos sem correspondente na tela: {', '.join(falt)} - ignorados")
    subs = {x["nrSeqExame"]: x for x in vo["subExams"]}
    def alvo(sq): v = env[sq]; return v if isinstance(v, str) else v[0]
    conf = [(nomes[sq], gaso_num(sub_val(subs[sq])), alvo(sq)) for sq in env
            if gaso_num(sub_val(subs[sq])) not in (None, 0) and vdiff(gaso_num(sub_val(subs[sq])), alvo(sq))]
    if conf and forcar_hgb_hct and not forcar:
        sl_h = set(GASO_SLUGS["hb"] + GASO_SLUGS["hct"])
        conf_outros = [(n, o, f) for n, o, f in conf if _slug(n) not in sl_h]
        if not conf_outros:
            conf = []
        else:
            conf = conf_outros
    if conf and not forcar:
        print(f"  {tag}: já tem valor diferente salvo ({'; '.join(f'{n}: {vtxt(o)} ≠ {vtxt(f)}' for n, o, f in conf)}) - não sobrescrevi (use --forcar)")
        return
    novo = gaso_payload(vo, env)
    if dump:
        json.dump([H(novo)], open(dump, "w"), ensure_ascii=False, indent=1); print(f"  payload salvo em {dump}")
    for sq in env:
        o = gaso_num(sub_val(subs[sq]))
        print(f"     {nomes[sq]:<12} {('-' if o in (None, '') else vtxt(o)):>8} -> {vtxt(alvo(sq))}  [{subs[sq].get('ieFormatoResultado')}]")
    if dry:
        print(f"  [dry-run] {tag}: {it['NM_EXAME'].strip()}: nada gravado"); return
    r, cons, b = t.salvar(novo, seq, nse)
    if not (r or {}).get("saved"):
        print(f"  {tag}: save retornou saved={r and r.get('saved')} - VERIFICAR"); return
    if (cons or {}).get("DS_CONSISTENCIA_P"): print(f"  {tag}: consistência: {cons['DS_CONSISTENCIA_P']}")
    avisos = [f"{x.get('nmExame')}: {x.get('dsResultado')}" for x in (r or {}).get("referenceValueRecords", [])]
    _HIST_SALVOS.append((t, it, b["ResultVO"]))
    lid = {x["nrSeqExame"]: gaso_num(sub_val(x)) for x in b["ResultVO"]["subExams"]}
    erros = [(nomes[sq], lid.get(sq), alvo(sq)) for sq in env if lid.get(sq) is None or vdiff(lid[sq], alvo(sq))]
    print(f"  {tag}: salvo (status {b['ResultVO'].get('ieStatusAtend')}); releitura " +
          ("ok em todos os campos" if not erros else "DIVERGÊNCIA: " + "; ".join(f"{n} lido {o} esperado {f}" for n, o, f in erros)))
    if avisos: print("     avisos de referência: " + "; ".join(avisos))


def cmd_gaso(z, atend, a, dry, forcar, dump=None):
    vals = {opt: getattr(a, opt) for _, opt, _ in GASO_FIELDS if getattr(a, opt) is not None}
    if not vals and a.obs is None: sys.exit("informe ao menos um analito")
    data, prs = prescricoes(z, atend)
    telas = [t for t in (Resultado(z, atend, nr, write=not dry).abrir() for nr in prs) if t.items]
    gasos = [(t, it) for t in telas for it in t.items if str(it.get("CD_EXAME", "")).upper().startswith(GASO_SIGLAS) or "GASOM" in str(it.get("NM_EXAME", "")).upper()]
    aplicar = bool(getattr(a, "hgb_hct_max", False))
    atual = {}
    if "hb" in vals:
        try: atual["hgb"] = parse_val(vals["hb"])[0]
        except ValueError: pass
    if "hct" in vals:
        try: atual["hct"] = parse_val(vals["hct"])[0]
        except ValueError: pass
    if atual:
        mh, mc = aplicar_hgb_hct_entre_exames(z, atend, telas, atual, "gaso", aplicar=aplicar, dry=dry)
        if aplicar:
            if mh is not None: vals["hb"] = num_txt(mh)
            if mc is not None: vals["hct"] = num_txt(mc)
    if gasos:
        for t, it in gasos:
            print(f"Gasometria: {it['CD_EXAME']} {it['NM_EXAME'].strip()} (prescr {t.nr} seq {it['NR_SEQ_PRESCR']})")
            gaso_lancar(t, it, vals, a.obs, dry, forcar, dump, forcar_hgb_hct=aplicar)
    else:
        print("Gasometria: nenhuma em Digitação neste atendimento.")
    siglas = {it["CD_EXAME"].upper() for t in telas for it in t.items}
    pedidos = []
    for label, opt, eq in GASO_FIELDS:
        if opt in vals:
            s = next((e for e in eq if e in siglas), None)
            if s: pedidos.append((s, None, vals[opt]))
    if not pedidos:
        print("Bioquímica: nenhum exame equivalente em Digitação."); return
    print("Bioquímica equivalente: " + ", ".join(f"{k}={v}" for k, _, v in pedidos))
    lancar(z, atend, pedidos, dry, forcar, telas)


# ---------------- Hemograma Completo (HC, 202020380) ----------------
# Descobertas no HAR do 803328: a tela envia TODOS os subexames V/DV com qtResultado em texto
# ("3.88", "0") e dsResultado=None. Plaquetas (1076, DV) é enviada em 10^9/L ("409") e o servidor
# grava x1000 (409000); reenviar 409000 grava 409000000. Leucócitos Totais e absolutos são
# recalculados pelo servidor (ieCampoCalculo=A), mas a tela também os envia; o CLI envia calculados.
HEMO_SIGLA = "HC"
HEMO_DIRETOS = [("rbc", 536, "Hemácias"), ("hgb", 1473, "Hemoglobina"), ("hct", 1472, "Hematócrito"),
                ("vcm", 540, "VCM"), ("hcm", 541, "HCM"), ("chcm", 542, "CHCM"), ("rdw", 539, "RDW"),
                ("wbc", 1489, "Leucócitos"), ("vpm", 36966, "VPM")]
HEMO_DIF = [("bast", 36601, 545, "Bastonetes"), ("neu", 1480, 546, "Segmentados"), ("lym", 36603, 549, "Linfócitos"), ("mon", 1487, 550, "Monócitos"),
            ("eos", 36602, 547, "Eosinófilos"), ("bas", 36607, 548, "Basófilos")]
HEMO_TOT, HEMO_PCT_TOT, HEMO_PLT = 36513, 36623, 1076
HEMO_FATOR_SRV = {HEMO_PLT: 1000}   # gravado = enviado * fator


def half_up(x):
    import decimal
    return int(decimal.Decimal(str(x)).quantize(decimal.Decimal("1"), rounding=decimal.ROUND_HALF_UP))


def hemo_percentuais(v, wbc_total=0):
    p = {k: half_up(float(str(v.get(k) or 0).replace(",", "."))) for k, *_ in HEMO_DIF}
    while sum(p.values()) > 100:
        if p["bas"] > 0: p["bas"] -= 1
        else:
            k = min((k for k in p if p[k] > 0), key=lambda k: p[k]); p[k] -= 1
    while sum(p.values()) < 100:
        k = max(p, key=lambda k: p[k]); p[k] += 1
    # Regra obrigatória do laboratório: Eosinófilos >= 1 sempre; se Leucócitos Totais > 10.000,
    # também Bastonetes >= 1. Os pontos acrescentados saem do maior percentual (total fica 100).
    minimos = {"eos": 1}
    if wbc_total > 10000: minimos["bast"] = 1
    for k, m in minimos.items():
        if p[k] < m:
            add = m - p[k]; p[k] = m
            maior = max((x for x in p if x not in minimos), key=lambda x: p[x])
            p[maior] -= add
            print(f"Regra mínima: {k} ajustado para {m}; {maior} reduzido em {add} (agora {p[maior]})")
    return p


def num_txt(x):
    f = float(x)
    return str(int(f)) if f == int(f) else repr(round(f, 6))


def hemo_alvo(a):
    """{nrSeqExame: valor numérico a ENVIAR}; e {nrSeqExame: valor esperado na releitura}."""
    env = {}
    for opt, seq, _ in HEMO_DIRETOS:
        env[seq] = parse_val(getattr(a, opt))[0]
    wbc = env[1489]; tot = half_up(wbc * 1000); env[HEMO_TOT] = tot
    p = hemo_percentuais({k: getattr(a, k, 0) for k, *_ in HEMO_DIF}, tot)
    for k, sp, sa, _ in HEMO_DIF:
        env[sp] = p[k]; env[sa] = half_up(p[k] / 100 * tot)
    env[HEMO_PCT_TOT] = sum(p.values())
    env[HEMO_PLT] = parse_val(a.plt)[0]
    esp = {s: v * HEMO_FATOR_SRV.get(s, 1) for s, v in env.items()}
    return env, esp, p


def hemo_nomes():
    n = {seq: nm for _, seq, nm in HEMO_DIRETOS}
    for _, sp, sa, nm in HEMO_DIF: n[sp] = nm + " %"; n[sa] = nm + " abs"
    n.update({HEMO_TOT: "Leucócitos Totais", HEMO_PCT_TOT: "Total %", HEMO_PLT: "Plaquetas"})
    return n


def hemo_lidos(vo):
    out = {}
    for s in vo["subExams"]:
        if s.get("ieFormatoResultado") in ("V", "DV"):
            q = s.get("qtResultado")
            out[s["nrSeqExame"]] = None if q in (None, "") else float(q)
    return out


def hemo_payload(vo, env):
    novo = norm_inst(copy.deepcopy(vo))
    for s in novo["subExams"]:
        if s.get("ieFormatoResultado") not in ("V", "DV"): continue
        seq = s["nrSeqExame"]
        if seq in env: v = env[seq]
        else:
            q = s.get("qtResultado")
            v = None if q in (None, "") else float(q) / HEMO_FATOR_SRV.get(seq, 1)
        s["qtResultado"] = None if v is None else num_txt(v)
        s["dsResultado"] = None
    return novo


def cmd_ler_hemo(t, it, vo):
    nomes = hemo_nomes(); lid = hemo_lidos(vo)
    print(f"  Hemograma ({it['CD_EXAME']} seq {it['NR_SEQ_PRESCR']}, status {vo.get('ieStatusAtend')}):")
    for seq, nm in nomes.items():
        v = lid.get(seq)
        print(f"     {nm:<20} [{seq}] = {'-' if v in (None, 0) else num_txt(v).replace('.', ',')}")


def cmd_hemo(z, atend, a, dry, forcar, dump=None):
    env, esp, p = hemo_alvo(a)
    nomes = hemo_nomes()
    print("Percentuais: " + ", ".join(f"{k}={p[k]}" for k in p) + f" (soma {sum(p.values())})")
    data, telas = abrir_telas(z, atend, write=not dry)
    hit = [(t, it) for t in telas for it in t.items if str(it.get("CD_EXAME", "")).upper() == HEMO_SIGLA]
    if not hit: print("Hemograma Completo: não está em Digitação neste atendimento."); return
    aplicar = bool(getattr(a, "hgb_hct_max", False))
    atual = {"hgb": env[1473], "hct": env[1472]}
    mh, mc = aplicar_hgb_hct_entre_exames(z, atend, telas, atual, "hemo", aplicar=aplicar, dry=dry)
    if aplicar:
        if mh is not None: env[1473] = mh; esp[1473] = mh
        if mc is not None: env[1472] = mc; esp[1472] = mc
    for t, it in hit:
        seq, nse = it["NR_SEQ_PRESCR"], it["NR_SEQ_EXAME"]
        tag = f"HC (prescr {t.nr} seq {seq})"
        if exame_externo_bloqueado(it):
            print(f"  {msg_bloqueio_externo(it)}"); continue
        if it.get("IE_STATUS_ATEND") != 30 or seq not in t.nodes:
            print(f"  {tag}: status {it.get('IE_STATUS_ATEND')} - não está em Digitação, ignorado"); continue
        vo = t.clicar(seq, nse)["ResultVO"]
        lid = hemo_lidos(vo)
        falta = [s for s in env if s not in lid]
        if falta: print(f"  {tag}: campos ausentes na tela {falta} - abortado"); continue
        dif = [(s, lid[s], esp[s]) for s in esp if lid[s] not in (None, 0) and abs(lid[s] - esp[s]) > 1e-9]
        if dif and getattr(a, "hgb_hct_max", False) and not forcar:
            dif = [(s, o, n) for s, o, n in dif if s not in (1473, 1472)]
        if dif and not forcar:
            print(f"  {tag}: já tem valores diferentes salvos - não sobrescrevi (use --forcar):")
            for s, o, n in dif: print(f"     {nomes[s]}: salvo {num_txt(o)} -> novo {num_txt(n)}")
            continue
        novo = hemo_payload(vo, env)
        if dump:
            json.dump([H(novo)], open(dump, "w"), ensure_ascii=False, indent=1); print(f"  payload salvo em {dump}")
        for s in env:
            print(f"     {nomes[s]:<20} {('-' if lid[s] in (None, 0) else num_txt(lid[s])):>10} -> envia {num_txt(env[s]):>8} (grava {num_txt(esp[s])})")
        if dry:
            print(f"  [dry-run] {tag}: nada gravado"); continue
        r, cons, b = t.salvar(novo, seq, nse)
        if not (r or {}).get("saved"):
            print(f"  {tag}: save retornou saved={r and r.get('saved')} - VERIFICAR"); continue
        if (cons or {}).get("DS_CONSISTENCIA_P"): print(f"  {tag}: consistência: {cons['DS_CONSISTENCIA_P']}")
        avisos = [f"{x.get('nmExame')}: {x.get('dsResultado')}" for x in (r or {}).get("referenceValueRecords", [])]
        _HIST_SALVOS.append((t, it, b["ResultVO"]))
        rl = hemo_lidos(b["ResultVO"])
        erros = [(s, rl.get(s), esp[s]) for s in esp if rl.get(s) is None or abs(rl[s] - esp[s]) > 1e-9]
        print(f"  {tag}: salvo (status {b['ResultVO'].get('ieStatusAtend')}); releitura " +
              ("ok em todos os campos" if not erros else "DIVERGÊNCIA: " + "; ".join(f"{nomes[s]} lido {o} esperado {n}" for s, o, n in erros)))
        if avisos: print("     avisos de referência: " + "; ".join(avisos))


# ---------- HGB/HCT: maior valor entre hemograma e gasometria ----------
# Quando o mesmo atendimento tem HC e gasometria, HGB/HB e HCT são lançados
# com o maior valor das duas tiras, igual nos dois exames. Não mexe na regra
# mínima de eosinófilos. Exame liberado (status 40) nunca é regravado.

def _eh_item_hemo(it):
    return str(it.get("CD_EXAME", "")).upper() == HEMO_SIGLA


def _eh_item_gaso(it):
    return str(it.get("CD_EXAME", "")).upper().startswith(GASO_SIGLAS) or "GASOM" in str(it.get("NM_EXAME", "")).upper()


def _pares_exame(telas, pred):
    return [(t, it) for t in (telas or []) for it in t.items if pred(it)]


def _vo_exame(t, it):
    seq = it["NR_SEQ_PRESCR"]
    if seq not in t.nodes:
        return None
    return t.clicar(seq, it.get("NR_SEQ_EXAME"))["ResultVO"]


def ler_hgb_hct_do_hemo(vo):
    """HGB/HCT salvos no Hemograma Completo. 0 ou vazio = ainda não digitado."""
    lid = hemo_lidos(vo or {"subExams": []})
    def limpo(v):
        return None if v in (None, 0) else float(v)
    return {"hgb": limpo(lid.get(1473)), "hct": limpo(lid.get(1472))}


def ler_hgb_hct_do_gaso(vo):
    """HGB/HCT salvos na gasometria (campos HB/HGB e Hct/HT)."""
    out = {"hgb": None, "hct": None}
    if not vo:
        return out
    for opt, dest in (("hb", "hgb"), ("hct", "hct")):
        x = gaso_sub(vo, opt)
        if not x:
            continue
        v = gaso_num(sub_val(x))
        if v not in (None, 0) and isinstance(v, (int, float)):
            out[dest] = float(v)
    return out


def hgb_hct_max_lote(hemo, gaso):
    """Unifica HGB/HB e HCT no maior valor das duas tiras (dicts de strings do arquivo de lote).
    Devolve (hemo, gaso, mensagens) com cópias; não altera os dicts originais.
    Só ajusta um campo se os dois lados tiverem valor numérico."""
    hemo, gaso = dict(hemo or {}), dict(gaso or {})
    msgs = []

    def pega(d, *ks):
        for k in ks:
            if k in d and d[k] not in (None, ""):
                try:
                    f, _dec, _t = parse_val(d[k])
                    return k, f, str(d[k])
                except (ValueError, TypeError):
                    return k, None, str(d[k])
        return None, None, None

    def aplica(nome, hemo_keys, gaso_keys):
        hk, hv, hr = pega(hemo, *hemo_keys)
        gk, gv, gr = pega(gaso, *gaso_keys)
        if hv is None or gv is None:
            return
        mx = max(hv, gv)
        txt = hr if abs(hv - mx) <= 1e-9 else gr
        if hk:
            hemo[hk] = txt
        if gk:
            gaso[gk] = txt
        if abs(hv - mx) > 1e-9 or abs(gv - mx) > 1e-9:
            msgs.append(f"{nome}: hemo {hr} × gaso {gr} → {txt} nos dois")

    aplica("HGB/HB", ("hgb", "hb"), ("hb", "hgb"))
    aplica("HCT", ("hct", "ht"), ("hct", "ht"))
    return hemo, gaso, msgs


def _achar_exames_liberados(z, atend, telas, pred):
    """Se o outro exame não está nas telas já abertas (status 30), procura nos liberados (40), só leitura."""
    if _pares_exame(telas, pred):
        return []
    try:
        data = collect(z, atend, phases=(LIBERADO_STATUS,))
    except Exception:
        return []
    prs = []
    for a in data:
        if any(pred(it) for it in a.get("exames") or []):
            nr = a["row"]["NR_PRESCRICAO"]
            if nr not in prs:
                prs.append(nr)
    extra = []
    for nr in prs:
        try:
            t = Resultado(z, atend, nr, write=False).abrir()
        except Exception:
            continue
        extra.extend((t, it) for it in t.items if pred(it))
    return extra


def hemo_atualizar_hgb_hct(t, it, hgb, hct, dry):
    """Regrava só HGB e HCT de um HC em Digitação (status 30). Não mexe no resto nem na regra de eos."""
    seq, nse = it["NR_SEQ_PRESCR"], it["NR_SEQ_EXAME"]
    tag = f"HC (prescr {t.nr} seq {seq})"
    if it.get("IE_STATUS_ATEND") != 30 or seq not in t.nodes:
        print(f"  {tag}: status {it.get('IE_STATUS_ATEND')} — não regravo HGB/HCT (só status 30, nunca liberado)")
        return
    vo = t.clicar(seq, nse)["ResultVO"]
    lid = hemo_lidos(vo)
    env, nomes = {}, hemo_nomes()
    if hgb is not None:
        env[1473] = hgb
    if hct is not None:
        env[1472] = hct
    if not env:
        return
    for s, v in list(env.items()):
        print(f"     {nomes.get(s, s):<20} {('-' if lid.get(s) in (None, 0) else num_txt(lid[s])):>10} -> envia {num_txt(v)}")
    if dry:
        print(f"  [dry-run] {tag}: HGB/HCT do hemograma não gravados")
        return
    novo = hemo_payload(vo, env)
    r, cons, b = t.salvar(novo, seq, nse)
    if not (r or {}).get("saved"):
        print(f"  {tag}: save retornou saved={r and r.get('saved')} - VERIFICAR")
        return
    if (cons or {}).get("DS_CONSISTENCIA_P"):
        print(f"  {tag}: consistência: {cons['DS_CONSISTENCIA_P']}")
    rl = hemo_lidos(b["ResultVO"])
    erros = [(s, rl.get(s), v) for s, v in env.items() if rl.get(s) is None or abs(rl[s] - v) > 1e-9]
    print(f"  {tag}: HGB/HCT atualizados (status {b['ResultVO'].get('ieStatusAtend')}); releitura " +
          ("ok" if not erros else "DIVERGÊNCIA: " + "; ".join(f"{nomes[s]} lido {o} esperado {n}" for s, o, n in erros)))


def aplicar_hgb_hct_entre_exames(z, atend, telas, atual, origem, aplicar=False, dry=False):
    """Compara HGB/HCT do lançamento atual com o outro exame já salvo no atendimento.
    atual: {'hgb': float|None, 'hct': float|None}; origem: 'hemo' ou 'gaso'.
    Sempre avisa se divergir e qual é o maior. Com aplicar=True (--hgb-hct-max),
    devolve o máximo e regrava o outro exame somente se ele estiver em status 30
    (nunca se estiver liberado). Falha na leitura não bloqueia o save atual.
    Devolve (hgb, hct) a usar no exame atual (inalterados se não aplicar)."""
    hgb_out, hct_out = atual.get("hgb"), atual.get("hct")
    pred = _eh_item_gaso if origem == "hemo" else _eh_item_hemo
    try:
        pares = _pares_exame(telas, pred)
        if aplicar:
            pares = pares + _achar_exames_liberados(z, atend, telas, pred)
    except Exception as e:
        print(f"  AVISO: não consegui localizar o outro exame para comparar HGB/HCT ({e})")
        return hgb_out, hct_out
    if not pares:
        return hgb_out, hct_out

    lidos = []
    for t, it in pares:
        try:
            vo = _vo_exame(t, it)
        except Exception as e:
            print(f"  AVISO: não li HGB/HCT de {it.get('CD_EXAME')} ({e})")
            continue
        if not vo:
            continue
        vals = ler_hgb_hct_do_gaso(vo) if origem == "hemo" else ler_hgb_hct_do_hemo(vo)
        st = it.get("IE_STATUS_ATEND")
        vals.update(t=t, it=it, status=st,
                    tag=f"{it.get('CD_EXAME')} (prescr {t.nr} seq {it['NR_SEQ_PRESCR']}, status {st})")
        lidos.append(vals)
    if not lidos:
        return hgb_out, hct_out

    def max_campo(chave):
        av = atual.get(chave)
        outros = [(x, x.get(chave)) for x in lidos if x.get(chave) not in (None,)]
        if av is None or not outros:
            return None, []
        mx = av
        for _x, v in outros:
            if v > mx:
                mx = v
        divergiu = any(vdiff(av, v) for _x, v in outros)
        return mx, (outros if divergiu else [])

    mx_hgb, div_hgb = max_campo("hgb")
    mx_hct, div_hct = max_campo("hct")

    def fmt(nome, av, mx, outros):
        partes = [f"{origem} {vtxt(av)}"] + [f"{x['tag']} {vtxt(v)}" for x, v in outros]
        return f"{nome}: {' | '.join(partes)} → maior {vtxt(mx)}"

    avisos = []
    if div_hgb:
        avisos.append(fmt("HGB/HB", atual.get("hgb"), mx_hgb, div_hgb))
    if div_hct:
        avisos.append(fmt("HCT", atual.get("hct"), mx_hct, div_hct))
    if avisos:
        print("  HGB/HCT divergem entre hemograma e gasometria (" + "; ".join(avisos) + ").")
        if not aplicar:
            print("  Use --hgb-hct-max para gravar o maior valor nos dois exames (só status 30; nunca em exame liberado).")

    if not aplicar:
        return hgb_out, hct_out

    if mx_hgb is not None:
        hgb_out = mx_hgb
    if mx_hct is not None:
        hct_out = mx_hct
    if avisos:
        print(f"  --hgb-hct-max: HGB={'-' if hgb_out is None else vtxt(hgb_out)} "
              f"HCT={'-' if hct_out is None else vtxt(hct_out)} nos dois (exame liberado não é regravado).")

    for x in lidos:
        it, t, st = x["it"], x["t"], x["status"]
        if st != 30:
            print(f"  {x['tag']}: não regravo HGB/HCT (só status 30, nunca liberado)")
            continue
        precisa = False
        if mx_hgb is not None and x.get("hgb") is not None and vdiff(x["hgb"], mx_hgb):
            precisa = True
        if mx_hct is not None and x.get("hct") is not None and vdiff(x["hct"], mx_hct):
            precisa = True
        if not precisa:
            continue
        if origem == "hemo":
            vals = {}
            if mx_hgb is not None and x.get("hgb") is not None:
                vals["hb"] = num_txt(mx_hgb)
            if mx_hct is not None and x.get("hct") is not None:
                vals["hct"] = num_txt(mx_hct)
            if vals:
                print(f"  {x['tag']}: atualizando HGB/HCT para o maior valor")
                gaso_lancar(t, it, vals, None, dry, True)
        else:
            print(f"  {x['tag']}: atualizando HGB/HCT para o maior valor")
            hemo_atualizar_hgb_hct(t, it,
                                   mx_hgb if x.get("hgb") is not None else None,
                                   mx_hct if x.get("hct") is not None else None, dry)
    return hgb_out, hct_out


# ---------------- Conferir exames liberados (só leitura) ----------------
# Status 40 = Exame Liberado. Nunca salva, aprova nem altera nada.
# Tabelas PLAUS_* e CRITICO_* são editáveis (limites de referência do laboratório).

def parse_dt_arg(txt, fim_do_dia=False):
    """Aceita DD/MM/AAAA, DD/MM/AAAA HH:MM ou DD/MM/AAAA HH:MM:SS (fuso America/Sao_Paulo)."""
    t = (txt or "").strip()
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            d = dt.datetime.strptime(t, fmt)
            break
        except ValueError:
            d = None
    if d is None:
        raise ValueError(f"data inválida: {txt!r} (use DD/MM/AAAA[ HH:MM[:SS]])")
    if fmt == "%d/%m/%Y" and fim_do_dia:
        d = d.replace(hour=23, minute=59, second=59)
    return d.replace(tzinfo=TZ)


def instant_of(dtime):
    return {"@class": "java.time.Instant", "type": "INSTANT",
            "value": dtime.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")}


def liberado_master_body(ini, fim, atend=None, page=1, rpp=200):
    """Réplica do filtro Exames Pendentes > Pós-analítica > Status = Exame Liberado."""
    b = copy.deepcopy(TPL["498026_master"])
    st = LIBERADO_STATUS
    ini_i, fim_i = instant_of(ini), instant_of(fim)
    p = b["parameters"]
    p["DT_INICIAL"], p["DT_FINAL"] = copy.deepcopy(ini_i), copy.deepcopy(fim_i)
    p["IE_RESULT_STAGES"] = st
    p["IE_STATUS_ATEND"] = st
    p["NR_ATENDIMENTO"] = atend
    if "filterValues" in b:
        fv = b["filterValues"]
        fv["DT_INICIAL"], fv["DT_FINAL"] = copy.deepcopy(ini_i), copy.deepcopy(fim_i)
        fv["IE_RESULT_STAGES"] = st
        fv["NR_ATENDIMENTO"] = atend
    b["page"], b["pageBegin"], b["recordsPerPage"] = page, page, rpp
    return b


def liberado_child_body(ini, fim, row, atend=None):
    b = copy.deepcopy(TPL["691864_child"])
    st = LIBERADO_STATUS
    ini_i, fim_i = instant_of(ini), instant_of(fim)
    p = b["parameters"]
    pf = p["PARENT_FILTER_PARAMS"]
    pf["DT_INICIAL"], pf["DT_FINAL"] = copy.deepcopy(ini_i), copy.deepcopy(fim_i)
    pf["IE_RESULT_STAGES"] = st
    pf["NR_ATENDIMENTO"] = atend
    p["IE_STATUS_ATEND"] = st
    p["DT_INICIAL"], p["DT_FINAL"] = copy.deepcopy(ini_i), copy.deepcopy(fim_i)
    p["PENDING_PRESCRIPTION_VALUES"] = {k: to_request_value(v) for k, v in row.items()}
    return b


def listar_liberados(z, ini, fim, atend=None, rpp=200):
    """Lista TODAS as amostras liberadas do período (pagina até esgotar qtTotalRegistros)."""
    rows, page, total = [], 1, None
    while True:
        body = liberado_master_body(ini, fim, atend=atend, page=page, rpp=rpp)
        raw = z.post("WCPanelDataProvider/getDataSource", [body]) or {}
        dados = raw.get("dados") or {}
        chunk = dados.get("linhasResultSet") or []
        if total is None:
            total = int(dados.get("qtTotalRegistros") or 0)
        rows.extend(chunk)
        if not chunk or len(rows) >= total:
            break
        page += 1
        if page > 200:
            raise RuntimeError(f"paginação liberados excedeu 200 páginas ({len(rows)}/{total})")
    return rows, total if total is not None else len(rows)


# --- Tabelas editáveis de plausibilidade e crítico ---
# Chave = slug do nmExame / CD_EXAME. Bounds: (min_plaus, max_plaus) — fora = possível digitação.
# Unidades usuais do lab HMMCC (Hb g/dL, PLT /mm³ gravado, WBC totais /mm³, K mmol/L, ...).
PLAUS_BOUNDS = {
    # hematologia
    "hemoglobina": (2.0, 25.0), "hgb": (2.0, 25.0), "hb": (2.0, 25.0),
    "hematocrito": (5.0, 75.0), "hct": (5.0, 75.0),
    "hemacias": (0.5, 9.0), "rbc": (0.5, 9.0),  # ×10^6/µL
    "vcm": (40.0, 150.0), "hcm": (10.0, 50.0), "chcm": (20.0, 45.0), "rdw": (5.0, 40.0), "vpm": (3.0, 20.0),
    "plaquetas": (1_000.0, 2_000_000.0), "plt": (1_000.0, 2_000_000.0),
    # "Leucócitos" do HC (10³/µL) vs "Leucócitos Totais" (/mm³) vs EAS piócitos (campo simples)
    "leucocitos": (0.1, 200.0), "wbc": (0.1, 200.0),
    "leucocitostotais": (100.0, 200_000.0),
    "leucocitospiocitos": (0.0, 500.0),  # campo simples do EAS
    "leucocitosx1000": (0.0, 500_000.0),
    "celulasepiteliais": (0.0, 500.0), "celulasepiteliaisx1000": (0.0, 500_000.0),
    "hemaciasx1000": (0.0, 500_000.0),
    "hemaciasedimento": (0.0, 500.0),  # EAS simples (evita bound de RBC sanguíneo)
    "phurina": (4.5, 9.0), "ph": (6.5, 8.0),  # ph urina sobrescrito no analisador se URN1
    # bioquímica
    "potassio": (1.0, 10.0), "k": (1.0, 10.0),
    "sodio": (90.0, 180.0), "na": (90.0, 180.0),
    "calcioionico": (0.3, 2.5), "cai": (0.3, 2.5), "caio": (0.3, 2.5),
    "glicose": (10.0, 800.0), "glicemia": (10.0, 800.0),
    "creatinina": (0.05, 30.0), "crea": (0.05, 30.0),
    "ureia": (2.0, 500.0), "urea": (2.0, 500.0),
    "bilirrubinatotal": (0.01, 40.0), "bilirrubinadireta": (0.0, 30.0), "bilirrubinaindireta": (0.0, 40.0),
    "tgo": (1.0, 5000.0), "tgp": (1.0, 5000.0), "ast": (1.0, 5000.0), "alt": (1.0, 5000.0),
    "pcr": (0.0, 500.0), "pcrp": (0.0, 500.0),
    "lactato": (0.1, 30.0), "lac": (0.1, 30.0),
    # gasometria
    "ph": (6.5, 8.0), "pco2": (5.0, 150.0), "po2": (10.0, 700.0),
    "hco3": (1.0, 60.0), "be": (-40.0, 40.0), "so2": (10.0, 100.0),
    # coagulação
    "rni": (0.5, 20.0), "inr": (0.5, 20.0), "tap": (5.0, 200.0), "tempo": (5.0, 200.0),
    "atividade": (1.0, 200.0), "ttpa": (5.0, 300.0),
    # outros
    "contagemdereticulocitos": (0.0, 50.0), "reticulocitos": (0.0, 50.0),
}

# Resultado crítico (plausível, mas pânico). (min_ok, max_ok) — fora = crítico.
# None em um lado = sem limite naquela ponta.
CRITICO_BOUNDS = {
    "hemoglobina": (7.0, None), "hgb": (7.0, None), "hb": (7.0, None),
    "plaquetas": (50_000.0, 1_000_000.0), "plt": (50_000.0, 1_000_000.0),
    "leucocitostotais": (2_000.0, 30_000.0),
    "leucocitos": (2.0, 30.0), "wbc": (2.0, 30.0),  # campo HC em 10³/µL
    "potassio": (2.8, 6.2), "k": (2.8, 6.2),
    "sodio": (120.0, 160.0), "na": (120.0, 160.0),
    "calcioionico": (0.8, 1.6), "cai": (0.8, 1.6), "caio": (0.8, 1.6),
    "glicose": (50.0, 400.0), "glicemia": (50.0, 400.0),
    "creatinina": (None, 5.0), "crea": (None, 5.0),  # adulto; RN tratado à parte
    "bilirrubinatotal": (None, 15.0),  # RN: >15 crítico
    "ph": (7.20, 7.60),
    "pco2": (20.0, 70.0),
    "lactato": (None, 4.0), "lac": (None, 4.0),
    "rni": (None, 4.0), "inr": (None, 4.0),
}

# Sorologias reagentes = crítico
SOROLOGIA_REAGENTE_SLUGS = (
    "hiv", "anti hiv", "trhiv", "sifilis", "vdrl", "fta", "hbsag", "antihbs", "hcv",
    "antihcv", "toxo", "toxoplasmose", "igm",
)


def _num_or_none(v):
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip().replace(",", "."))
    except ValueError:
        return None


def _idade_anos(dt_nasc, agora=None):
    if not dt_nasc:
        return None
    if isinstance(dt_nasc, dict):
        val = dt_nasc.get("value") or ""
        try:
            nasc = dt.datetime.fromisoformat(val.replace("Z", "+00:00")).astimezone(TZ).date()
        except ValueError:
            return None
    elif isinstance(dt_nasc, str):
        try:
            nasc = dt.datetime.fromisoformat(dt_nasc.replace("Z", "+00:00")).astimezone(TZ).date()
        except ValueError:
            return None
    else:
        return None
    hoje = (agora or dt.datetime.now(TZ)).date()
    return (hoje - nasc).days / 365.25


def _is_rn(idade_anos, ds_idade=None, nome=None):
    if idade_anos is not None and idade_anos < 28 / 365.25:
        return True
    blob = " ".join(str(x or "") for x in (ds_idade, nome)).lower()
    return blob.startswith("rn ") or "rn de " in blob or "recem" in _slug(blob) or "recém" in blob


def _campo_keys(nm, cd=None, exame_cd=None):
    """Chaves de classificação a partir do nmExame (NÃO herdar bounds do CD do exame pai)."""
    keys = []
    if nm:
        keys.append(_slug(nm))
    alias_map = {
        "k+": "potassio", "na+": "sodio", "cai": "calcioionico", "caio": "calcioionico",
        "hgb": "hemoglobina", "hb": "hemoglobina", "hct": "hematocrito",
        "plt": "plaquetas", "wbc": "leucocitos", "crea": "creatinina", "urea": "ureia",
        "pcrp": "pcr", "lact": "lactato", "lac": "lactato",
        "inr": "rni", "ast": "tgo", "alt": "tgp",
    }
    out = []
    for k in keys:
        out.append(k)
        if k in alias_map:
            out.append(alias_map[k])
    s = keys[0] if keys else ""
    # matches específicos (ordem: mais específico primeiro)
    specific = [
        ("leucocitosx1000", ("leucocitosx1000", "piocitosx1000")),
        ("leucocitospiocitos", ("leucocitospiocitos", "piocitos")),
        ("leucocitostotais", ("leucocitostotais", "leucocitototal")),
        ("celulasepiteliaisx1000", ("celulasepiteliaisx1000",)),
        ("celulasepiteliais", ("celulasepiteliais",)),
        ("hemaciasx1000", ("hemaciasx1000",)),
        ("bilirrubinatotal", ("bilirrubinatotal",)),
        ("bilirrubinadireta", ("bilirrubinadireta",)),
        ("bilirrubinaindireta", ("bilirrubinaindireta",)),
        ("calcioionico", ("calcioionico", "calcioionizado")),
        ("contagemdereticulocitos", ("contagemdereticulocitos", "reticulocitos")),
        ("plaquetas", ("plaquetas", "plt")),
        ("hemoglobina", ("hemoglobina",)),
        ("hematocrito", ("hematocrito",)),
        ("creatinina", ("creatinina",)),
        ("potassio", ("potassio",)),
        ("sodio", ("sodio",)),
        ("glicose", ("glicose", "glicemia")),
        ("ureia", ("ureia",)),
        ("lactato", ("lactato",)),
        ("pco2", ("pco2",)),
        ("po2", ("po2",)),
        ("hco3", ("hco3",)),
        ("rni", ("rni", "inr")),
    ]
    for canon, needles in specific:
        if any(n == s or s.startswith(n) or n in s for n in needles):
            if canon not in out:
                out.append(canon)
    # Leucócitos "simples" do HC (não totais, não piócitos, não x1000)
    if "leucocito" in s and "totai" not in s and "total" not in s and "piocito" not in s and "x1000" not in s:
        if "leucocitos" not in out:
            out.append("leucocitos")
    # Hemácias: sangue (RBC) vs sedimento EAS
    if s == "hemacias" or (s.startswith("hemacias") and "x1000" not in s):
        # se o exame é EAS/URN1, tratar como sedimento
        ex = _slug(exame_cd or "")
        if ex in ("urn1", "eas", "urina") or "urina" in ex:
            out = [k for k in out if k not in ("hemacias", "rbc")]
            out.append("hemaciasedimento")
        else:
            if "hemacias" not in out:
                out.append("hemacias")
    # pH urinário
    if s == "ph" or s.startswith("ph"):
        ex = _slug(exame_cd or "")
        if ex in ("urn1", "eas") or "urina" in ex:
            out = [k for k in out if k != "ph"]
            out.append("phurina")
        elif "ph" not in out:
            out.append("ph")
    # não classificar idade / eTFG / observação como creatinina etc.
    if s.startswith("idade") or "etfg" in s or "filtracaoglomerular" in s or s.startswith("observ"):
        return [s]
    return out


def _lookup_bound(table, keys):
    for k in keys:
        if k in table:
            return table[k], k
    return None, None


def _provavel_escala(v, lo, hi):
    """Sugere valor ÷10/100/1000 se cair na faixa plausível."""
    if v is None:
        return None
    for f in (10, 100, 1000, 10000):
        c = v / f
        if (lo is None or c >= lo) and (hi is None or c <= hi):
            return c
    for f in (10, 100, 1000):
        c = v * f
        if (lo is None or c >= lo) and (hi is None or c <= hi):
            return c
    return None


def _fmt_val(v):
    if v is None:
        return "-"
    if isinstance(v, float):
        if abs(v) >= 1000 and abs(v - round(v)) < 1e-9:
            return f"{int(round(v)):,}".replace(",", ".")
        s = f"{v:.6f}".rstrip("0").rstrip(".")
        return s.replace(".", ",")
    return str(v)


def _achado(tipo, paciente, atend, presc, exame, campo, valor, motivo, provavel=None, unidade=""):
    return {
        "tipo": tipo,
        "paciente": paciente or "",
        "atendimento": atend,
        "prescricao": presc,
        "exame": exame or "",
        "campo": campo or "",
        "valor": valor,
        "unidade": unidade or "",
        "motivo": motivo,
        "valor_provavel": provavel,
    }


def _analisar_vo(vo, meta, achados):
    """Classifica campos de um ResultVO. meta: paciente, atend, presc, exame, idade, is_rn."""
    paciente, atend, presc, exame = meta["paciente"], meta["atend"], meta["presc"], meta["exame"]
    idade, is_rn = meta.get("idade"), meta.get("is_rn")
    subs = list(vo.get("subExams") or [])
    by_slug = {_slug(x.get("nmExame")): x for x in subs}
    nums = {}  # slug -> float
    campos_lidos = 0

    for x in subs:
        campos_lidos += 1
        nm = (x.get("nmExame") or "").strip()
        if not nm or nm.lower().startswith("observ"):
            continue
        slug = _slug(nm)
        fmt = x.get("ieFormatoResultado")
        unidade = x.get("dsUnidadeMedida") or ""
        keys = _campo_keys(nm, exame_cd=meta.get("cd"))
        # ignora campos administrativos
        if slug.startswith("idade") or slug.startswith("observ"):
            nums[slug] = _num_or_none(x.get("qtResultado")) if fmt in ("V", "DV") else None
            continue

        if fmt in ("V", "DV"):
            v = _num_or_none(x.get("qtResultado"))
            nums[slug] = v
            if v is None:
                continue
            pr_min = _num_or_none(x.get("prMinimo") if x.get("prMinimo") is not None else x.get("qtMinima"))
            pr_max = _num_or_none(x.get("prMaximo") if x.get("prMaximo") is not None else x.get("qtMaxima"))

            is_plt = any(k in ("plaquetas", "plt") for k in keys)
            is_etfg = "etfg" in slug or "filtracaoglomerular" in slug
            # 1) heurística 10× referência (pula quando ref e valor estão em escalas diferentes, ex. PLT)
            skip_10x = is_plt or is_etfg or (pr_max is not None and pr_max < 1000 and v >= 1000)
            if not skip_10x and pr_max is not None and v > 10 * pr_max and pr_max > 0:
                prov = _provavel_escala(v, pr_min, pr_max)
                achados.append(_achado("digitacao", paciente, atend, presc, exame, nm, v,
                    f"valor {_fmt_val(v)} > 10× limite superior de referência ({_fmt_val(pr_max)})",
                    provavel=prov, unidade=unidade))
                continue
            if not skip_10x and pr_min is not None and pr_min > 0 and v < pr_min / 10:
                prov = _provavel_escala(v, pr_min, pr_max)
                achados.append(_achado("digitacao", paciente, atend, presc, exame, nm, v,
                    f"valor {_fmt_val(v)} < referência mínima/10 ({_fmt_val(pr_min)})",
                    provavel=prov, unidade=unidade))
                continue

            # 2) bounds de plausibilidade
            bound, bk = _lookup_bound(PLAUS_BOUNDS, keys)
            if bound:
                lo, hi = bound
                if (lo is not None and v < lo) or (hi is not None and v > hi):
                    prov = _provavel_escala(v, lo, hi)
                    achados.append(_achado("digitacao", paciente, atend, presc, exame, nm, v,
                        f"fora da faixa fisiológica plausível ({_fmt_val(lo)}–{_fmt_val(hi)}) para {bk}",
                        provavel=prov, unidade=unidade))
                    continue

            # 3) crítico (só se ainda plausível; nunca aplicar bound de crea em eTFG)
            crit, ck = _lookup_bound(CRITICO_BOUNDS, keys)
            if crit and not is_etfg:
                clo, chi = crit
                aplicar = True
                if ck in ("creatinina", "crea") and is_rn:
                    aplicar = False
                if aplicar:
                    abaixo = clo is not None and v < clo
                    acima = chi is not None and v > chi
                    if abaixo or acima:
                        lado = "abaixo" if abaixo else "acima"
                        lim = clo if abaixo else chi
                        achados.append(_achado("critico", paciente, atend, presc, exame, nm, v,
                            f"resultado crítico ({lado} de {_fmt_val(lim)})", unidade=unidade))
                        continue

            # WBC (10³/µL) digitado em escala absurda (milhões) — nunca aplicar a Leucócitos Totais
            if ("leucocitos" in keys or "wbc" in keys) and "leucocitostotais" not in keys                     and "piocito" not in slug and "x1000" not in slug and "totai" not in slug:
                if v > 200:
                    prov = _provavel_escala(v, 0.1, 200)
                    achados.append(_achado("digitacao", paciente, atend, presc, exame, nm, v,
                        "leucócitos em escala incompatível (esperado ~10³/µL)",
                        provavel=prov, unidade=unidade))

        else:
            # texto / lista
            ds = (x.get("dsResultado") or "").strip()
            # sorologia reagente
            if ds and _slug(ds) in ("reagente", "positivo", "reativo", "detectado", "reag"):
                if any(any(s.replace(" ", "") in k for s in SOROLOGIA_REAGENTE_SLUGS) for k in keys) \
                   or any(s.replace(" ", "") in slug for s in SOROLOGIA_REAGENTE_SLUGS):
                    achados.append(_achado("critico", paciente, atend, presc, exame, nm, ds,
                        "sorologia/teste reagente ou positivo"))

    # ---- inconsistências internas ----
    def g(*cands):
        for c in cands:
            if c in nums and nums[c] is not None:
                return nums[c]
        for s, v in nums.items():
            if v is None:
                continue
            # match exato ou slug que É o cand / começa com cand (não "crea" ⊆ "creativa")
            for c in cands:
                if s == c or s.startswith(c) or s.endswith(c):
                    # evita creatina⊆creativa: exige fronteira mínima
                    if c == "crea" and "creatinina" not in s and s != "crea":
                        continue
                    return v
        return None

    # leucograma %
    pct_keys = [s for s, v in nums.items() if v is not None and (
        s.endswith("pct") or s in ("bastonetes", "segmentados", "neutrofilos", "linfocitos",
                                   "monocitos", "eosinofilos", "basofilos") or
        (s.endswith("") and any(x in s for x in ("bastonete", "segmentado", "neutrofilo",
                                                  "linfocito", "monocito", "eosinofilo", "basofilo"))
         and "abs" not in s and "absolut" not in s and "total" not in s))]
    # Prefer explicit percentuais do HC
    pct_vals = []
    for s, v in nums.items():
        if v is None:
            continue
        if s in ("bastonetes", "segmentados", "linfocitos", "monocitos", "eosinofilos", "basofilos"):
            pct_vals.append((s, v))
        elif s.endswith("porcentagem") or (s.endswith("") and "percent" in s):
            pct_vals.append((s, v))
    # HC: percentuais tipicamente 0–100 e somam ~100; absolutos são milhares
    pct_only = [(s, v) for s, v in pct_vals if v <= 100]
    if len(pct_only) >= 4:
        soma = sum(v for _, v in pct_only)
        if abs(soma - 100) > 1.5:
            achados.append(_achado("digitacao", paciente, atend, presc, exame,
                "Leucograma %", soma,
                f"soma dos percentuais = {_fmt_val(soma)} (esperado ≈ 100)"))

    hb = g("hemoglobina", "hgb", "hb")
    ht = g("hematocrito", "hct")
    rbc = g("hemacias", "rbc")
    vcm = g("vcm")
    chcm = g("chcm")
    if hb is not None and ht is not None and hb > 0:
        # Ht ≈ 3 × Hb (em g/dL e %)
        esperado = 3 * hb
        if esperado > 0 and abs(ht - esperado) / max(esperado, 1) > 0.25:
            achados.append(_achado("digitacao", paciente, atend, presc, exame,
                "Ht vs Hb", f"Hb={_fmt_val(hb)} Ht={_fmt_val(ht)}",
                f"Ht diverge de 3×Hb em >25% (esperado ≈ {_fmt_val(esperado)})"))
        if ht > 0:
            chcm_calc = hb / ht * 100
            if chcm is not None and abs(chcm - chcm_calc) > 2.5:
                achados.append(_achado("digitacao", paciente, atend, presc, exame,
                    "CHCM", chcm,
                    f"CHCM informado {_fmt_val(chcm)} ≠ Hb/Ht×100 ({_fmt_val(chcm_calc)})"))
    if ht is not None and rbc is not None and rbc > 0 and vcm is not None:
        vcm_calc = ht / rbc * 10
        if abs(vcm - vcm_calc) > 8:
            achados.append(_achado("digitacao", paciente, atend, presc, exame,
                "VCM", vcm,
                f"VCM informado {_fmt_val(vcm)} ≠ Ht/RBC×10 ({_fmt_val(vcm_calc)})"))

    bt = g("bilirrubinatotal")
    bd = g("bilirrubinadireta")
    bi = g("bilirrubinaindireta")
    if bt is not None and bd is not None and bd > bt + 0.05:
        achados.append(_achado("digitacao", paciente, atend, presc, exame,
            "Bilirrubina Direta", bd,
            f"BD ({_fmt_val(bd)}) > BT ({_fmt_val(bt)})"))
    if bt is not None and bd is not None and bi is not None:
        if abs(bi - (bt - bd)) > 0.15:
            achados.append(_achado("digitacao", paciente, atend, presc, exame,
                "Bilirrubina Indireta", bi,
                f"BI ({_fmt_val(bi)}) ≠ BT−BD ({_fmt_val(bt - bd)})"))

    # pH sanguíneo (gasometria); urina tem faixa própria (phurina) e não entra aqui
    ex_cd = _slug(meta.get("cd") or "")
    if ex_cd not in ("urn1", "eas") and "urina" not in ex_cd and "urin" not in _slug(exame):
        ph = g("ph")
        if ph is not None and (ph < 6.8 or ph > 7.8):
            if not any(a["campo"] and _slug(a["campo"]) == "ph" and a["tipo"] == "digitacao"
                       and a["prescricao"] == presc and a["exame"] == exame for a in achados):
                achados.append(_achado("digitacao", paciente, atend, presc, exame,
                    "pH", ph, f"pH fora de 6,8–7,8 ({_fmt_val(ph)})"))

    # EAS sedimento pares
    for simple_s, x1000_s, label in EAS_SED_PAIRS:
        a, b = by_slug.get(simple_s), by_slug.get(x1000_s)
        if not a or not b:
            continue
        va, vb = _num_or_none(a.get("qtResultado")), _num_or_none(b.get("qtResultado"))
        if va is None and vb is None:
            continue
        if vb is not None and vb >= 1_000_000:
            prov = vb / 1000 if va is None else va
            achados.append(_achado("digitacao", paciente, atend, presc, exame,
                label + " (x1000)", vb,
                f"x1000 = {_fmt_val(vb)} (≥ 1.000.000) — provável escala errada (simples×1000 no campo x1000)",
                provavel=va * 1000 if va is not None else vb / 1000))
        elif va is not None and vb is not None:
            esperado = va * 1000
            if abs(vb - esperado) > max(1.0, 0.05 * esperado):
                achados.append(_achado("digitacao", paciente, atend, presc, exame,
                    label, f"{_fmt_val(va)} / x1000={_fmt_val(vb)}",
                    f"par inconsistente: x1000 deveria ser {_fmt_val(esperado)} (simples×1000)"))

    # TAP tempo 0 com AP%/RNI preenchidos
    tempo = None
    rni = g("rni", "inr")
    ativ = None
    for s, v in nums.items():
        if v is None:
            continue
        if "tempo" in s and ("tap" in s or "protrombina" in s or s == "tempo"):
            tempo = v
        if "atividade" in s or s in ("ap", "atividadeprotrombinica"):
            ativ = v
    if tempo is not None and tempo == 0 and (rni not in (None, 0) or ativ not in (None, 0)):
        achados.append(_achado("digitacao", paciente, atend, presc, exame,
            "Tempo TAP", tempo,
            f"tempo = 0 com RNI/atividade preenchidos (RNI={_fmt_val(rni)}, atividade={_fmt_val(ativ)})"))

    # Beta HCG conclusão vs valor
    hcg_val = None
    hcg_conc = None
    for x in subs:
        slug = _slug(x.get("nmExame"))
        if "betahcg" in slug or slug in ("hcg", "bhcg") or ("hcg" in slug and "obs" not in slug):
            if x.get("ieFormatoResultado") in ("V", "DV"):
                hcg_val = _num_or_none(x.get("qtResultado"))
            else:
                ds = (x.get("dsResultado") or "").strip()
                if ds:
                    hcg_conc = ds
        if "conclus" in slug or "interpret" in slug or "resultado" == slug:
            ds = (x.get("dsResultado") or "").strip()
            if ds and hcg_conc is None and ("hcg" in _slug(exame) or "hcg" in slug):
                hcg_conc = ds
    if hcg_val is not None and hcg_conc:
        reag = _slug(hcg_conc) in ("reagente", "positivo", "reativo")
        nreag = _slug(hcg_conc) in ("naoreagente", "negativo", "naoagente", "nr")
        if hcg_val > 25 and nreag:
            achados.append(_achado("digitacao", paciente, atend, presc, exame,
                "Beta HCG", f"{_fmt_val(hcg_val)} / {hcg_conc}",
                "valor > 25 com conclusão NÃO REAGENTE"))
        if hcg_val < 5 and reag:
            achados.append(_achado("digitacao", paciente, atend, presc, exame,
                "Beta HCG", f"{_fmt_val(hcg_val)} / {hcg_conc}",
                "valor < 5 com conclusão REAGENTE"))

    # eTFG vazia com creatinina e idade >12 (só no exame CREA)
    crea = None
    for s, v in nums.items():
        if v is None:
            continue
        if s == "creatinina" or s.startswith("creatinina") or s == "dosagemdecreatinina":
            crea = v
            break
    if crea is None:
        for x in subs:
            sx = _slug(x.get("nmExame"))
            if sx == "creatinina" or (sx.startswith("creatinina") and "etfg" not in sx and "idade" not in sx):
                crea = _num_or_none(x.get("qtResultado"))
                if crea is not None:
                    break
    etfg = None
    idade_campo = None
    for s, v in nums.items():
        if v is None:
            continue
        if "etfg" in s or "filtracaoglomerular" in s or "taxadefiltracao" in s:
            etfg = v
        if s.startswith("idade"):
            idade_campo = v
    for x in subs:
        sx = _slug(x.get("nmExame"))
        if "etfg" in sx or "filtracaoglomerular" in sx:
            if etfg is None:
                etfg = _num_or_none(x.get("qtResultado")) or _num_or_none(x.get("dsResultado"))
        if sx.startswith("idade") and idade_campo is None:
            idade_campo = _num_or_none(x.get("qtResultado")) or _num_or_none(x.get("dsResultado"))
    # só faz sentido no painel de creatinina
    exame_eh_crea = _slug(meta.get("cd") or "") in ("crea", "creatinina") or "creatinina" in _slug(exame)
    idade_ref = idade_campo if idade_campo is not None else idade
    if exame_eh_crea and crea not in (None, 0) and idade_ref is not None and idade_ref > 12:
        if etfg in (None, 0):
            achados.append(_achado("digitacao", paciente, atend, presc, exame,
                "eTFG", etfg if etfg is not None else "",
                f"eTFG vazia/0 com creatinina={_fmt_val(crea)} e idade={_fmt_val(idade_ref)} (>12 anos)"))

    return campos_lidos


def cmd_conferir(z, de=None, ate=None, atend=None, as_json=False, historico=True, dias=90):
    """Auditoria só-leitura de TODOS os exames liberados (status 40) do período.

    Ignora qualquer exame da mesma prescrição que ainda não esteja em status 40
    (Digitação, Em Análise, etc.). Nunca salva, aprova nem altera nada.
    """
    agora = dt.datetime.now(TZ)
    if de:
        ini = parse_dt_arg(de, fim_do_dia=False)
        if " " not in de.strip():
            ini = ini.replace(hour=0, minute=0, second=0)
    else:
        ini = dt.datetime.combine(agora.date(), dt.time(0, 0, 0), TZ)
    if ate:
        fim = parse_dt_arg(ate, fim_do_dia=True)
    else:
        fim = agora

    rows, total_srv = listar_liberados(z, ini, fim, atend=atend)
    # Filtra também pela hora da solicitação (DT_PRESCRICAO) — o mesmo campo das listagens.
    rows = filter_rows_by_prescr(sort_rows_by_prescr(rows), ini, fim)
    # agrupa por (atendimento, prescrição)
    grupos = {}
    for r in rows:
        key = (r.get("NR_ATENDIMENTO"), r.get("NR_PRESCRICAO"))
        grupos.setdefault(key, {"row": r, "rows": []})["rows"].append(r)

    if not as_json:
        print("=" * 72)
        print("CONFERÊNCIA DE RESULTADOS JÁ LIBERADOS (status 40) — só leitura.")
        print("NÃO é lista de pendentes. Pendentes: use `fila`, `listar` ou `digitacao`.")
        print("Nada será digitado, salvo, aprovado nem liberado.")
        print("=" * 72)
        print(f"Período (DT_PRESCRICAO): {ini.strftime('%d/%m/%Y %H:%M:%S')} → "
              f"{fim.strftime('%d/%m/%Y %H:%M:%S')} (America/Sao_Paulo)")
        if atend:
            print(f"Filtro atendimento: {atend}")
        print(f"Amostras liberadas listadas: {len(rows)} (servidor qtTotal={total_srv}); "
              f"prescrições distintas: {len(grupos)}")
        print()

    achados = []
    sem = []
    hist_todos = []
    hist_cache = {}
    n_exames = 0
    n_campos = 0
    n_ignorados = 0
    exames_com_achado = set()

    def _grupo_key(item):
        (at_i, nr), g = item
        d = row_dt_prescr(g["row"]) or dt.datetime(1970, 1, 1, tzinfo=TZ)
        return (d, at_i or 0, nr or 0)

    for (at_i, nr), g in sorted(grupos.items(), key=_grupo_key):
        row = g["row"]
        paciente = row.get("NM_PESSOA_FISICA") or ""
        ds_idade = row.get("DS_IDADE")
        idade = _idade_anos(row.get("DT_NASCIMENTO"), agora)
        is_rn = _is_rn(idade, ds_idade, paciente)
        dt_p = fmt_dt_prescr(row)
        dt_p_iso = row_dt_prescr(row).isoformat() if row_dt_prescr(row) else None
        if not as_json:
            print(f"== AT {at_i} | presc {nr} | {dt_p} | {paciente}"
                  f" | idade {ds_idade or (str(round(idade, 1)) + 'a' if idade is not None else '?')}"
                  f" | {row.get('DS_SETOR_ATUAL') or ''}")

        # abre a tela (write=False — sem procedure 1173 de preparação)
        t = Resultado(z, at_i, nr, write=False).abrir()
        if not t.items:
            if not as_json:
                print("   (sem itens na árvore de resultado)")
            continue

        n_ign_presc = 0
        for it in sorted(t.items, key=lambda i: i.get("NR_SEQ_PRESCR") or 0):
            seq = it.get("NR_SEQ_PRESCR")
            cd = (it.get("CD_EXAME") or "").strip()
            nm_ex = (it.get("NM_EXAME") or it.get("DS_PROCEDIMENTO") or cd).strip()
            exame_label = f"{cd} — {nm_ex}" if cd else nm_ex

            # Só status 40 (Exame Liberado). Pendentes da mesma presc ficam de fora.
            st_it = it.get("IE_STATUS_ATEND")
            try:
                st_it_i = int(st_it) if st_it is not None else None
            except (TypeError, ValueError):
                st_it_i = None
            if st_it_i is not None and st_it_i != LIBERADO_STATUS:
                n_ignorados += 1
                n_ign_presc += 1
                continue

            if seq not in t.nodes:
                if not as_json:
                    print(f"   {exame_label}: fora da árvore")
                sem.append({"paciente": paciente, "atendimento": at_i,
                            "prescricao": nr, "exame": exame_label,
                            "dt_prescricao": dt_p, "dt_prescricao_iso": dt_p_iso})
                n_exames += 1
                continue

            vo = t.build(seq)["ResultVO"]
            st_vo = vo.get("ieStatusAtend")
            try:
                st_vo_i = int(st_vo) if st_vo is not None else None
            except (TypeError, ValueError):
                st_vo_i = None
            # Confirma no VO: se ainda não for 40, ignora (não confere pendente).
            if st_vo_i is not None and st_vo_i != LIBERADO_STATUS:
                n_ignorados += 1
                n_ign_presc += 1
                continue
            if st_it_i is None and st_vo_i is None:
                # Sem status em item nem VO — não assume liberado.
                n_ignorados += 1
                n_ign_presc += 1
                continue

            n_exames += 1
            antes = len(achados)
            node = t.nodes[seq][1]
            idade_n = _idade_anos(node.get("DT_NASCIMENTO"), agora)
            if idade_n is not None:
                idade = idade_n
                is_rn = _is_rn(idade, ds_idade, paciente)
            meta = {"paciente": paciente, "atend": at_i, "presc": nr,
                    "exame": exame_label, "cd": cd, "idade": idade, "is_rn": is_rn,
                    "dt_prescricao": dt_p, "dt_prescricao_iso": dt_p_iso}
            n_campos += _analisar_vo(vo, meta, achados)
            for a in achados[antes:]:
                a["dt_prescricao"] = dt_p
                a["dt_prescricao_iso"] = dt_p_iso
            if len(achados) == antes:
                sem.append({"paciente": paciente, "atendimento": at_i,
                            "prescricao": nr, "exame": exame_label,
                            "dt_prescricao": dt_p, "dt_prescricao_iso": dt_p_iso})
            else:
                exames_com_achado.add((at_i, nr, exame_label))
            if not as_json:
                s = main_sub(vo)
                v = cur_value(vo)
                if str(cd).upper() == HEMO_SIGLA:
                    lid = hemo_lidos(vo)
                    resumo = f"Hb={_fmt_val(lid.get(1473))} Ht={_fmt_val(lid.get(1472))} " \
                             f"PLT={_fmt_val(lid.get(HEMO_PLT))} WBC_tot={_fmt_val(lid.get(HEMO_TOT))}"
                else:
                    resumo = _fmt_val(v) if v is not None else "-"
                    if s and s.get("dsUnidadeMedida"):
                        resumo += f" {s.get('dsUnidadeMedida')}"
                print(f"   {cd:<8} seq {seq:<4} {nm_ex[:40]:<40} = {resumo}  [status {vo.get('ieStatusAtend')}]")
            if historico and _vo_numericos(vo) and not exame_externo_bloqueado(it):
                try:
                    h = historico_exame(z, it, vo, at_i, dias, hist_cache, nr=nr)
                    h.update({"paciente": paciente, "atendimento": at_i, "dt_prescricao": dt_p})
                    hist_todos.append(h)
                    if not as_json:
                        print_historico(h, compacto=True, so_principais=True)
                        if h["sem_historico"]:
                            print(f"    AVISO: sem resultado anterior para {cd}")
                except Exception as e:
                    if not as_json:
                        print(f"    AVISO: histórico de {cd} não consultado ({e})")

        if not as_json and n_ign_presc:
            print(f"   ({n_ign_presc} exame(s) da mesma prescrição ainda não liberados — ignorados)")

    erros = [a for a in achados if a["tipo"] == "digitacao"]
    crits = [a for a in achados if a["tipo"] == "critico"]
    totais = {
        "prescricoes": len(grupos),
        "amostras_liberadas": len(rows),
        "exames": n_exames,
        "campos": n_campos,
        "ignorados_nao_liberados": n_ignorados,
        "erros_digitacao": len(erros),
        "criticos": len(crits),
        "sem_achados": len(sem),
    }

    if as_json:
        out = {
            "campo_hora": "DT_PRESCRICAO",
            "periodo": {"de": ini.isoformat(), "ate": fim.isoformat()},
            "status": LIBERADO_STATUS,
            "totais": totais,
            "erros_digitacao": erros,
            "criticos": crits,
            "sem_achados": sem,
            "historico": hist_todos if historico else None,
        }
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
        return out

    def _print_grupo(titulo, lista):
        print(f"\n## {titulo} ({len(lista)})")
        if not lista:
            print("  (nenhum)")
            return
        for a in lista:
            prov = f" | valor provável: {_fmt_val(a['valor_provavel'])}" if a.get("valor_provavel") is not None else ""
            uni = f" {a['unidade']}" if a.get("unidade") else ""
            hp = a.get("dt_prescricao") or "?"
            print(f"  • {a['paciente']} | AT {a['atendimento']} | presc {a['prescricao']} | {hp}")
            print(f"    exame: {a['exame']} | campo: {a['campo']} = {_fmt_val(a['valor'])}{uni}")
            print(f"    motivo: {a['motivo']}{prov}")

    _print_grupo("Possíveis erros de digitação", erros)
    _print_grupo("Resultados críticos", crits)
    print(f"\n## Sem achados ({len(sem)} exame(s))")
    if sem:
        for s in sem:
            hp = s.get("dt_prescricao") or "?"
            print(f"  • {s['paciente']} | AT {s['atendimento']} | presc {s['prescricao']} | {hp} | {s['exame']}")
    else:
        print("  (nenhum)")

    print("\n## Totais")
    print(f"  Prescrições conferidas: {totais['prescricoes']}")
    print(f"  Amostras liberadas:     {totais['amostras_liberadas']}")
    print(f"  Exames conferidos:      {totais['exames']}  (somente status {LIBERADO_STATUS})")
    print(f"  Campos conferidos:      {totais['campos']}")
    print(f"  Não liberados ignorados:{totais['ignorados_nao_liberados']}  "
          f"(exames da mesma presc ainda sem status 40)")
    print(f"  Erros de digitação:     {totais['erros_digitacao']}")
    print(f"  Resultados críticos:    {totais['criticos']}")
    print(f"  Sem achados:            {totais['sem_achados']}")
    if n_ignorados:
        print(f"\n{n_ignorados} exame(s) da mesma prescrição ainda não liberados (ignorados).")
    if historico:
        sem_ev = []
        if hist_todos:
            print("\n## Evolução clínica (PEP) por atendimento")
            por_at = {}
            for h in hist_todos:
                por_at.setdefault(h["atendimento"], []).append((h["exame"], h["nome"]))
            for at_h, exs in por_at.items():
                print(f"== AT {at_h}")
                sem_at, _m = print_notas(z, at_h, 1, exs)
                sem_ev.extend(f"{c} (AT {at_h})" for c in sem_at)
        hist_resumo_avisos(hist_todos, sem_ev if hist_todos else None, "nenhum trecho compatível nas notas recentes")
    return {"totais": totais, "erros_digitacao": erros, "criticos": crits, "sem_achados": sem}




# =====================================================================
# ---------- Histórico do paciente (só leitura) ----------
# Todo resultado digitado (normal ou alterado) é comparado com os resultados
# anteriores do MESMO exame do paciente (todas as passagens/atendimentos) e com
# a evolução clínica. Nada aqui grava, aprova ou libera — e nunca bloqueia o save.
#
# Serviços (descobertos nos bundles da tela, sem HAR):
#  - CorLabF3/getChartRecords {NR_SEQ_RESULTADO, NR_PRESCRICAO, NR_SEQ_EXAME}:
#    dados do gráfico "Resultados anteriores" da própria digitação. Devolve
#    {SERIE: [{NR_PRESCRICAO, QT_RESULT}]} com até 6 prescrições do paciente
#    terminando na informada (cruza atendimentos). Paginamos para trás pedindo
#    de novo com a prescrição mais antiga.
#  - CorLabF3/ativarExameLabResultItemAsHashMap {NR_PRESCRICAO}: itens da
#    prescrição (DT_COLETA, DT_APROVACAO, status, NR_SEQ_RESULTADO).
#  - CorLabF0/loadPatientData (feature 7008 "Consulta de Resultados"): atendimento
#    e CD_PESSOA_FISICA de uma prescrição.
#  - Exames sem série no gráfico (ex.: gasometria): lê os liberados (status 40)
#    do mesmo atendimento, como o `conferir`.
#  - Notas clínicas do PEP (feature 281): serviço ainda NÃO mapeado (precisa de
#    um HAR da aba "Notas clínicas" > Filtrar). O CLI avisa e segue.
# =====================================================================
F0_FEAT = {"Feature-Code": "7008", "Active-Feature-Code": "7008", "Feature-Route": "corlabf0"}
HIST_DIAS_PADRAO = 90
HIST_MAX_PAGINAS = 6          # 6 páginas x ~6 prescrições
HIST_LIMIAR_PCT = 50.0        # variação relativa que gera alerta
HIST_FALLBACK_MAX = 3         # nº de prescrições liberadas abertas no fallback (caro)
# Séries do gráfico do Hemograma (código da série -> nrSeqExame do subexame)
HEMO_CHART = {
    "0444_003": 536, "0444_004": 1473, "0444_006": 1472, "0444_007": 540, "0444_008": 541,
    "0444_009": 542, "0444_010": 539, "0444_021": 1489, "0444_024": 545, "0444_025": 546,
    "0444_027": 547, "0444_031": 549, "0444_032": 550, "0444_037": 1480, "0444_044": 1487,
    "LYMPH": 36603, "EO": 36602, "BASO": 36607, "Blas": 36605, "Prom": 36606,
}
# Grupos de exame -> palavras-chave para achar o trecho certo da evolução clínica.
HIST_GRUPOS = {
    "renal": {"exames": ("CREA", "UREA", "CLCR", "CRU", "MICRO", "PTUR", "PTU24", "AURS", "URN1", "EAS"),
              "nomes": ("creatin", "ureia", "uréia", "clearance", "proteinuria", "ácido úrico", "acido urico", "urina"),
              "palavras": ("FUNÇÃO RENAL", "FUNCAO RENAL", "DIURESE", "DIÁLISE", "DIALISE", "HEMODIÁLISE",
                           "HEMODIALISE", "TRS", "IRA", "LRA", "IRC", "DRC", "OLIGÚRIA", "OLIGURIA", "ANÚRIA",
                           "ANURIA", "CREATININA", "UREIA", "URÉIA", "NEFRO")},
    "hemato": {"exames": ("HC", "HB", "HT", "PLQ", "PLT", "RET", "COAG", "TAP", "TTPA", "RNI", "FIB", "DDIM"),
               "nomes": ("hemograma", "hemoglob", "hemat", "plaquet", "reticul", "protromb", "tromboplast"),
               "palavras": ("SANGRAMENTO", "HEMORRAG", "TRANSFUS", "CONCENTRADO DE HEMÁCIAS", "CH ", "HEMÁCIAS",
                            "PLAQUETAS", "ANEMIA", "HEMOGLOBINA", "ANTICOAG", "HEPARINA", "VARFARINA", "MELENA",
                            "HEMATÊMESE", "PLAQUETOPENIA", "LEUCOCITOSE", "NEUTROPENIA")},
    "eletrolitos": {"exames": ("NA+", "K+", "MG+", "CA", "CAI", "CAIO", "P", "FOSF", "CL", "CL-", "GASV", "GASA", "GASO"),
                    "nomes": ("sódio", "sodio", "potássio", "potassio", "magnés", "magnes", "cálcio", "calcio",
                              "fósforo", "fosforo", "cloro", "gasometria"),
                    "palavras": ("REPOSIÇÃO", "REPOSICAO", "DIÁLISE", "DIALISE", "HIPERCALEMIA", "HIPOCALEMIA",
                                 "HIPONATREMIA", "HIPERNATREMIA", "KCL", "SORO", "DISTÚRBIO", "DISTURBIO",
                                 "HIDRATAÇÃO", "ACIDOSE", "ALCALOSE", "VENTILAÇÃO", "VENTILACAO", "VM", "IOT",
                                 "FUNÇÃO RENAL", "DIURESE")},
    "hepatico": {"exames": ("TGO", "TGP", "BILI", "BT", "BD", "FA", "GGT", "ALB", "AMIL", "LIP", "DHL"),
                 "nomes": ("bilirrub", "transamin", "fosfatase", "gama", "albumin", "amilase", "lipase", "desidrogen"),
                 "palavras": ("FUNÇÃO HEPÁTICA", "FUNCAO HEPATICA", "HEPAT", "ICTERÍCIA", "ICTERICIA", "CIRROSE",
                              "COLESTASE", "PANCREAT", "ABDOME", "TGO", "TGP", "BILIRRUBINA")},
    "infeccioso": {"exames": ("PCR", "PCRP", "VHS", "PCT", "LAC", "LACT", "URO", "HEMOC", "CULT"),
                   "nomes": ("proteína c", "proteina c", "procalcit", "lactato", "cultura", "urocultura", "hemocultura"),
                   "palavras": ("INFECÇÃO", "INFECCAO", "SEPSE", "CHOQUE", "ANTIBIÓTICO", "ANTIBIOTICO", "ATB",
                                "FEBRE", "FEBRIL", "PNEUMONIA", "ITU", "FOCO", "CULTURA", "MEROPENEM", "VANCOMICINA",
                                "PIPERACILINA", "CEFTRIAXONA", "LACTATO")},
    "metabolico": {"exames": ("GLI", "GLIC", "HBA1C"),
                   "nomes": ("glicose", "glicemia", "hemoglobina glicada"),
                   "palavras": ("GLICEMIA", "INSULINA", "HIPOGLICEMIA", "HIPERGLICEMIA", "DIABETES", "DM", "HGT",
                                "DIETA", "NPT", "JEJUM")},
    "sorologia": {"exames": ("HIV", "VDRL", "TRS", "TRSIF", "HBSAG", "HCV", "ANTIHCV", "TRTOXO", "TOXG", "TOXM", "TRHBS", "TRHCV"),
                  "nomes": ("hiv", "vdrl", "sifilis", "sífilis", "treponem", "hepatite", "hbsag", "hcv", "toxoplasm"),
                  "palavras": ("HIV", "VDRL", "SIFILIS", "TREPONEMA", "TESTE RAPIDO", "TESTES RAPIDOS", "SOROLOGIA", "SOROLOGIAS",
                               "HBSAG", "HEPATITE", "HCV", "TOXO", "TOXOPLASMOSE", "PRE-NATAL", "PRE NATAL", "PRENATAL")},
    "imunohemato": {"exames": ("GP-TIP", "TIP", "ABO", "COOI", "COOD", "CI", "CD"),
                    "nomes": ("tipagem", "coombs", "grupo sangu", "fator rh"),
                    "palavras": ("TS", "TIPAGEM", "TIPO SANGUINEO", "FATOR RH", "RH", "ABO", "COOMBS", "ISOIMUNIZACAO",
                                 "IMUNOGLOBULINA ANTI-D", "RHOGAM", "O POSITIVO", "O NEGATIVO", "A POSITIVO", "A NEGATIVO",
                                 "B POSITIVO", "B NEGATIVO", "AB POSITIVO", "AB NEGATIVO")},
}
_HIST_SALVOS = []      # (Resultado, item, ResultVO relido) de cada save ok nesta execução


def hist_grupo(cd, nm=""):
    c = str(cd or "").upper().strip(); n = _sem_acento(nm or "").lower()
    for g, d in HIST_GRUPOS.items():
        if c in d["exames"] or any(_sem_acento(x).lower() in n for x in d["nomes"]):
            return g
    return None


def _kw_regex(p):
    k = re.escape(_sem_acento(p).upper().strip())
    return re.compile(r"(?<![A-Z0-9])" + k + (r"(?![A-Z0-9])" if len(p.strip()) <= 5 else ""))


def trecho_relevante(texto, cd, nm="", largura=200, max_trechos=2, grupo=None):
    """Trechos da evolução ligados ao grupo do exame (palavra-chave entre >>> <<<). (texto|None, grupo)."""
    txt = re.sub(r"<[^>]+>", " ", str(texto or "")); txt = re.sub(r"\s+", " ", txt).strip()
    g = grupo or hist_grupo(cd, nm)
    if not g:
        return None, None
    up = _sem_acento(txt).upper()
    if len(up) != len(txt):   # _sem_acento mudou o tamanho: usa o texto sem acento para recortar
        txt = _sem_acento(txt)
    hits = []
    for p in HIST_GRUPOS[g]["palavras"]:
        m = _kw_regex(p).search(up)
        if m:
            hits.append((m.start(), m.end()))
    # prioridade = ordem das palavras no grupo (ex.: FUNÇÃO RENAL antes de IRA)
    out = []; usados = []
    for a0, b0 in hits:
        if any(a <= a0 <= b for a, b in usados):
            continue
        a, b = max(0, a0 - 40), min(len(txt), b0 + largura)
        out.append(("…" if a else "") + txt[a:a0] + ">>>" + txt[a0:b0] + "<<<" + txt[b0:b] + ("…" if b < len(txt) else ""))
        usados.append((a, b))
        if len(out) >= max_trechos:
            break
    return (" | ".join(out) if out else None), g


PEP_FEAT = {"Feature-Code": "281", "Active-Feature-Code": "281", "Feature-Route": "atepaceh"}
# Grid "Notas clínicas" do PEP (WDBPanel EVOLUCAO_PACIENTE): visão/ativação/objeto do schematic 281.
PEP_NOTAS = {"table": "EVOLUCAO_PACIENTE", "visao": 29796, "ativacao": 6886, "obj": 40791, "filtro": 460773,
             "acao": "ActivateClinicalNotesAction"}
NOTAS_JANELA = 40     # quantas notas recentes ler para achar as compatíveis


def rtf_texto(rtf):
    """RTF (DS_EVOLUCAO) -> texto simples, sem chamar o servidor."""
    s = str(rtf or "")
    if not s.lstrip().startswith("{\\rtf"):
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s)).strip()
    out, i, n, pilha, pular = [], 0, len(s), [], False
    destinos = ("fonttbl", "colortbl", "stylesheet", "info", "pict", "generator", "*", "listtable", "listoverridetable", "themedata", "latentstyles")
    uc_skip = 0
    while i < n:
        c = s[i]
        if c == "{":
            pilha.append(pular); i += 1; continue
        if c == "}":
            pular = pilha.pop() if pilha else False; i += 1; continue
        if c == "\\":
            i += 1
            if i >= n:
                break
            c = s[i]
            if c in "\\{}":
                if not pular: out.append(c)
                i += 1; continue
            if c == "'":
                hx = s[i + 1:i + 3]; i += 3
                if not pular and uc_skip == 0:
                    try: out.append(bytes([int(hx, 16)]).decode("cp1252"))
                    except Exception: pass
                uc_skip = max(0, uc_skip - 1)
                continue
            if c == "*":
                pular = True; i += 1; continue
            m = re.match(r"([a-zA-Z]+)(-?\d+)? ?", s[i:])
            if not m:
                i += 1; continue
            w, arg = m.group(1), m.group(2); i += m.end()
            if w in destinos:
                pular = True
            elif pular:
                pass
            elif w in ("par", "line", "row", "sect", "page"):
                out.append("\n")
            elif w == "tab" or w == "cell":
                out.append(" ")
            elif w == "u" and arg:
                v = int(arg); out.append(chr(v + 65536 if v < 0 else v)); uc_skip = 1
            continue
        if c in "\r\n":
            i += 1; continue
        if not pular:
            if uc_skip:
                uc_skip -= 1
            else:
                out.append(c)
        i += 1
    t = "".join(out)
    t = re.sub(r"[ \t]+", " ", t)
    return re.sub(r"\n\s*\n+", "\n", t).strip()


def _pep_notas_req(atend, pf, rpp):
    agora = dt.datetime.now(TZ)
    pn = PEP_NOTAS
    pb = {"_schematicObjCode": pn["obj"], "isToReloadActivationParameters": True, "_dimensionValues": {},
          "IE_CONSIDERAR_DATAS": "N", "DT_INICIO": instant_of(agora - dt.timedelta(days=15)), "DT_FIM": instant_of(agora),
          "IE_EVOLUCOES": "300", "IE_SUMARIO": "S", "IE_ATENCAO_PRIMARIA_F": "N", "IE_ATENCAO_SECUNDARIA_F": "N",
          "IE_ATENCAO_TERCIARIA_F": "N", "IE_TYPE_PRESENTATION": "N", "_filterCode": pn["filtro"], "_checkoutFilters": [],
          "IE_TODAS_PACIENTE": "A", "NR_ATENDIMENTO": int(atend), "IE_SOAP": None, "CD_PESSOA_FISICA": str(pf or ""),
          "IS_ALLPATIENT": "A", "IE_NIVEIS_LIB": "T", "LISTAS_FILTROS": {}, "CD_EVOLUCAO": 0,
          "NR_ATENDIMENTO_CARTA": int(atend), "CD_FUNCAO_ATIVA": 281}
    return {"tipo": "RequisicaoDataSource", "@class": "br.com.wheb.vo.componentes.metaData.RequisicaoDataSource",
            "page": 1, "fieldActivators": {}, "selectFirstRecord": False, "paramsByName": pb, "legendDef": {},
            "functionVariables": {}, "tableName": pn["table"], "nrSeqVisao": pn["visao"], "nrSeqAtivacao": pn["ativacao"],
            "featureCode": 281, "tableDescription": f"{pn['table']}_281_{pn['visao']}_dg", "schematicsObj": pn["obj"],
            "tipoAtivacao": 6, "inicioPagina": 1, "actionName": pn["acao"], "qtRegistrosPagina": int(rpp),
            "qtMaxRegistros": 0, "unificarCountRegistros": True, "withoutCache": False}


def _pf_do_atendimento(z, atend):
    """CD_PESSOA_FISICA do paciente pelo atendimento (fila/liberados ou prescrição)."""
    for ph in (30, 40):
        try:
            if ph == 30:
                rows = z.datasource(master_body(30, atend, ini=dt.datetime.now(TZ) - dt.timedelta(days=30), fim=dt.datetime.now(TZ)))
            else:
                rows, _ = listar_liberados(z, dt.datetime.now(TZ) - dt.timedelta(days=90), dt.datetime.now(TZ), atend=atend)
        except Exception:
            rows = []
        for r in rows:
            if r.get("CD_PESSOA_FISICA"):
                return str(r["CD_PESSOA_FISICA"])
    return None


def notas_clinicas(z, atend, n=1, pf=None, janela=NOTAS_JANELA):
    """Notas clínicas liberadas do PEP (mais recentes primeiro). Só leitura.
    Retorna (lista, motivo_se_vazia); cada nota: dt, profissional, tipo, subtipo, setor, texto."""
    try:
        pf = pf or _pf_do_atendimento(z, atend)
        d = z.post("DataSourceProvider/getDataSource", [_pep_notas_req(atend, pf, max(int(janela), int(n)))], feat=PEP_FEAT) or {}
    except Exception as e:
        return [], f"erro ao ler notas clínicas do PEP: {e}"
    rows = ((d.get("dados") or {}).get("linhasResultSet")) or []
    notas = []
    for r in rows:
        if r.get("DT_INATIVACAO") or (r.get("IE_SITUACAO") and r.get("IE_SITUACAO") != "A"):
            continue
        notas.append({"cd": r.get("CD_EVOLUCAO"), "dt": _dt_local(r.get("DT_EVOLUCAO")),
                      "liberada": bool(r.get("DT_LIBERACAO")), "profissional": (r.get("NM_MEDICO") or "").strip(),
                      "tipo": (r.get("DS_TIPO_EVOLUCAO") or "").strip(), "subtipo": (r.get("DS_SUBTIPO_EVOLUCAO") or "").strip(),
                      "setor": (r.get("DS_SETOR_ATENDIMENTO") or "").strip(), "atendimento": r.get("NR_ATENDIMENTO"),
                      "texto": rtf_texto(r.get("DS_EVOLUCAO"))})
    notas.sort(key=lambda x: x["dt"] or dt.datetime(1970, 1, 1, tzinfo=TZ), reverse=True)
    if not notas:
        return [], "nenhuma nota clínica no PEP para este atendimento"
    return notas, None


def _dt_local(v):
    if isinstance(v, dict) and "dados" in v:
        v = v.get("dados")
    return instant_to_local(v)


def _presc_info(z, nr, cache):
    """Itens da prescrição (datas/status) + atendimento. Só leitura, com cache."""
    nr = int(nr)
    if nr in cache:
        return cache[nr]
    d = z.post("CorLabF3/ativarExameLabResultItemAsHashMap", [H({"NR_PRESCRICAO": nr, "IE_GERAR_RESULT_PRESCR": False,
               "IE_INTEG_CURVA_AMOSTRA": "N", "NR_SEQ_GRUPO_EXAME": 0})]) or {}
    itens = d.get("dados") or []
    info = {"nr": nr, "itens": itens, "atend": None, "pf": None}
    if itens:
        try:
            p = z.post("CorLabF0/loadPatientData", [H({"NR_PRESCRICAO": nr, "NR_SEQ_EXAME": itens[0].get("NR_SEQ_EXAME"),
                       "NR_ATENDIMENTO": "", "NR_SEQ_GRUPO": "", "IE_FORMATO_RESULT": ""})], feat=F0_FEAT) or {}
            info["atend"] = p.get("NR_ATENDIMENTO"); info["pf"] = p.get("CD_PESSOA_FISICA")
        except Exception:
            pass
    cache[nr] = info
    return info


def _item_do_exame(info, nse=None, cd=None):
    for it in info["itens"]:
        if (nse is not None and it.get("NR_SEQ_EXAME") == nse) or (cd and str(it.get("CD_EXAME", "")).upper() == str(cd).upper()):
            return it
    return None


def _chart(z, seq_res, nr, nse):
    try:
        return z.post("CorLabF3/getChartRecords", [H({"NR_SEQ_RESULTADO": seq_res, "NR_PRESCRICAO": int(nr), "NR_SEQ_EXAME": nse})]) or {}
    except Exception:
        return {}


def hist_series(z, nr, seq_res, nse, cd, dias, cache, max_pag=HIST_MAX_PAGINAS):
    """{serie: {presc: valor}} das prescrições ANTERIORES (exclui a atual), dentro de `dias`."""
    limite = dt.datetime.now(TZ) - dt.timedelta(days=dias)
    series, vistos = {}, set()
    cur_nr, cur_res = int(nr), seq_res
    for _ in range(max_pag):
        ch = _chart(z, cur_res, cur_nr, nse)
        ch = {k: v for k, v in ch.items() if v}
        if not ch:
            break
        ordem = []
        for k, lst in ch.items():
            for e in lst:
                p = e.get("NR_PRESCRICAO")
                if p is None:
                    continue
                series.setdefault(k, {})[int(p)] = e.get("QT_RESULT")
                if int(p) not in ordem:
                    ordem.append(int(p))
        novos = [p for p in ordem if p not in vistos]
        vistos.update(ordem)
        if not novos:
            break
        mais_antigo = min(novos)
        if mais_antigo == cur_nr:
            break
        info = _presc_info(z, mais_antigo, cache)
        it = _item_do_exame(info, nse, cd)
        d = _dt_local((it or {}).get("DT_COLETA")) or _dt_local((it or {}).get("DT_APROVACAO"))
        if not it or (d and d < limite) or len(ordem) < 2:
            break
        cur_nr, cur_res = mais_antigo, it.get("NR_SEQ_RESULTADO")
    for k in series:
        series[k].pop(int(nr), None)
    return series


def _vo_numericos(vo):
    """{nrSeqExame: (nome, valor_float, unidade)} dos subexames numéricos com valor."""
    out = {}
    for x in (vo or {}).get("subExams") or []:
        if x.get("ieFormatoResultado") not in ("V", "DV", "P"):
            continue
        v = _num_or_none(x.get("prResultado") if x.get("ieFormatoResultado") == "P" else x.get("qtResultado"))
        if v is None:
            continue
        out[x["nrSeqExame"]] = ((x.get("nmExame") or "").strip(), v, x.get("dsUnidadeMedida") or "")
    return out


def _hist_fallback_liberados(z, atend, cd, nr_atual, dias, cache, limite_presc=HIST_FALLBACK_MAX):
    """Sem série no gráfico: abre (só leitura) as últimas prescrições LIBERADAS do mesmo atendimento."""
    ini = dt.datetime.now(TZ) - dt.timedelta(days=dias); fim = dt.datetime.now(TZ)
    try:
        rows, _ = listar_liberados(z, ini, fim, atend=atend)
    except Exception:
        return {}
    prs = sorted({int(r["NR_PRESCRICAO"]) for r in rows if r.get("NR_PRESCRICAO") and int(r["NR_PRESCRICAO"]) != int(nr_atual)}, reverse=True)
    out = {}; abertas = 0
    falta = [p for p in prs[:12] if p not in cache]
    if len(falta) > 1 and BUILD_WORKERS > 1:   # só leitura: dados das prescrições em paralelo (enche o cache)
        with ThreadPoolExecutor(max_workers=min(BUILD_WORKERS, len(falta))) as ex:
            list(ex.map(lambda p: _presc_info(z, p, cache), falta))
    for p in prs:
        if abertas >= limite_presc:
            break
        info = _presc_info(z, p, cache)
        it = _item_do_exame(info, None, cd)
        if not it or it.get("IE_STATUS_ATEND") != LIBERADO_STATUS:
            continue
        try:
            t = Resultado(z, atend, p, write=False).abrir()
            if it["NR_SEQ_PRESCR"] not in t.nodes:
                continue
            vo = t.build(it["NR_SEQ_PRESCR"])["ResultVO"]
        except Exception:
            continue
        abertas += 1
        for sq, (nm, v, un) in _vo_numericos(vo).items():
            out.setdefault(sq, {})[p] = v
    return out


def _tendencia(vals):
    """vals em ordem cronológica (antigo→novo)."""
    v = [x for x in vals if x is not None][-4:]
    if len(v) < 2:
        return "sem tendência (1 valor)"
    a, b = v[0], v[-1]
    base = abs(a) if a else (abs(b) or 1.0)
    pct = (b - a) / base * 100
    if abs(pct) < 10:
        return "estável"
    return "subindo" if pct > 0 else "caindo"


def _critico(nm, cd, v):
    keys = _campo_keys(nm, exame_cd=cd)
    b, _k = _lookup_bound(CRITICO_BOUNDS, keys)
    if not b or v is None:
        return False
    lo, hi = b
    return (lo is not None and v < lo) or (hi is not None and v > hi)


def historico_exame(z, it, vo, atend, dias=HIST_DIAS_PADRAO, cache=None, nr=None):
    """Compara o VO atual com os anteriores. Devolve dict com campos e avisos (só leitura)."""
    cache = {} if cache is None else cache
    cd = str(it.get("CD_EXAME") or "").upper().strip()
    nm_ex = (it.get("NM_EXAME") or "").strip()
    nr = int(nr or it.get("NR_PRESCRICAO") or (vo or {}).get("exam", {}).get("nrPrescricao") or 0)
    nse = it.get("NR_SEQ_EXAME"); seq_res = it.get("NR_SEQ_RESULTADO")
    atuais = _vo_numericos(vo)
    try:
        st_vo = int((vo or {}).get("ieStatusAtend") or 0)
    except (TypeError, ValueError):
        st_vo = 0
    nao_digitado = st_vo < 35 and atuais and all(v == 0 for _n, v, _u in atuais.values())
    if nao_digitado:   # em Digitação com tudo 0 = ainda não digitado: mostra só o histórico
        atuais = {sq: (n, None, u) for sq, (n, v, u) in atuais.items()}
    if not atuais and st_vo < 35:   # campos numéricos ainda vazios (None)
        atuais = {x["nrSeqExame"]: ((x.get("nmExame") or "").strip(), None, x.get("dsUnidadeMedida") or "")
                  for x in (vo or {}).get("subExams") or [] if x.get("ieFormatoResultado") in ("V", "DV", "P")}
        nao_digitado = bool(atuais)
    main = main_sub(vo) if vo else None
    series = hist_series(z, nr, seq_res, nse, cd, dias, cache) if seq_res else {}
    if (main and len(atuais) > 1 and cd not in {k.upper() for k in series}
            and not (atuais.get(main["nrSeqExame"], (0, None))[1])):
        atuais.pop(main["nrSeqExame"], None)   # linha-título (ex.: "Gasometria Venosa"), não é analito
    # séries do gráfico -> nrSeqExame do VO
    por_sq = {}
    for k, vals in series.items():
        if cd == HEMO_SIGLA:
            sq = HEMO_CHART.get(k)
        elif k.upper() == cd and main:
            sq = main["nrSeqExame"]
        else:
            sq = next((s for s, (n, v, u) in atuais.items() if _slug(n) == _slug(k)), None)
        if sq is None:
            continue
        por_sq[sq] = vals
    fonte = "gráfico Resultados anteriores"
    if not por_sq:
        por_sq = _hist_fallback_liberados(z, atend, cd, nr, dias, cache)
        fonte = "liberados do atendimento"
    limite = dt.datetime.now(TZ) - dt.timedelta(days=dias)
    campos = []
    for sq, (nm, cur, un) in atuais.items():
        hist = []
        for p, v in (por_sq.get(sq) or {}).items():
            info = _presc_info(z, p, cache)
            itp = _item_do_exame(info, nse, cd) or {}
            st = itp.get("IE_STATUS_ATEND")
            d = _dt_local(itp.get("DT_COLETA")) or _dt_local(itp.get("DT_APROVACAO"))
            if d and d < limite:
                continue
            v = _num_or_none(v)
            if v is None or (v == 0 and (st or 0) < 35):
                continue      # não digitado
            hist.append({"prescricao": p, "atendimento": info.get("atend"), "dt": d, "valor": v, "status": st})
        hist.sort(key=lambda h: (h["dt"] or dt.datetime(1970, 1, 1, tzinfo=TZ), h["prescricao"]))
        c = {"sq": sq, "campo": nm, "atual": cur, "unidade": un, "historico": hist, "avisos": []}
        if cur is None:
            if hist:
                c["tendencia"] = _tendencia([h["valor"] for h in hist])
            elif len(atuais) == 1:
                c["avisos"].append("sem resultado anterior")
        elif not hist:
            if len(atuais) == 1 or sq == (main or {}).get("nrSeqExame") or (cd == HEMO_SIGLA and sq in (1473, 1489)):
                c["avisos"].append("sem resultado anterior")
        else:
            ult = hist[-1]["valor"]
            c["delta"] = cur - ult
            c["pct"] = (cur - ult) / abs(ult) * 100 if ult else None
            c["tendencia"] = _tendencia([h["valor"] for h in hist] + [cur])
            if c["pct"] is not None and abs(c["pct"]) > HIST_LIMIAR_PCT and abs(cur - ult) > 1e-9:
                c["avisos"].append(f"mudança grande vs último ({c['pct']:+.0f}%)")
            elif c["pct"] is None and cur and not ult:
                c["avisos"].append("mudança grande vs último (antes 0)")
            ca, cu = _critico(nm, cd, ult), _critico(nm, cd, cur)
            if cu and not ca:
                c["avisos"].append("passou a faixa crítica (antes não era)")
            elif ca and not cu:
                c["avisos"].append("saiu da faixa crítica")
        campos.append(c)
    sem_hist = not any(c["historico"] for c in campos)
    return {"exame": cd, "nome": nm_ex, "prescricao": nr, "fonte": fonte, "campos": campos,
            "sem_historico": sem_hist, "nao_digitado": bool(nao_digitado)}


def _fmt_d(d):
    return d.strftime("%d/%m %H:%M") if d else "?"


def print_historico(h, compacto=True, max_ant=4, so_principais=False):
    cab = f"  HISTÓRICO {h['exame']} {h['nome'][:40]}"
    print(cab)
    if not h["campos"]:
        print("    (sem campo numérico salvo para comparar)")
        return
    for c in h["campos"]:
        if so_principais and not c["avisos"] and not c["historico"]:
            continue
        cur = f"{_fmt_val(c['atual'])} {c['unidade']}".strip() if c["atual"] is not None else "(não digitado)"
        if not c["historico"]:
            if c["avisos"]:
                print(f"    {c['campo'][:28]:<28} atual {cur} | AVISO: sem resultado anterior")
            continue
        ant = c["historico"][-max_ant:]
        txt = " → ".join(f"{_fmt_val(x['valor'])} ({_fmt_d(x['dt'])}" + (f" AT {x['atendimento']}" if x.get("atendimento") else "") + ")" for x in ant)
        pct = f" ({c['pct']:+.0f}%)" if c.get("pct") is not None else ""
        if c["atual"] is None:
            linha = f"    {c['campo'][:28]:<28} atual {cur} | último {_fmt_val(ant[-1]['valor'])} | {c.get('tendencia', '')}"
        else:
            linha = f"    {c['campo'][:28]:<28} atual {cur} | Δ {_fmt_val(round(c['delta'], 4))}{pct} | {c['tendencia']}"
        if c["avisos"]:
            linha += " | ⚠ " + "; ".join(c["avisos"])
        print(linha)
        if not compacto or c["avisos"] or len(h["campos"]) <= 3:
            print(f"      anteriores: {txt}")


def hist_resumo_avisos(hs, sem_evolucao=None, motivo=None):
    """Resumo final: exames sem anterior / com mudança / sem evolução compatível."""
    sem_ant = [h["exame"] for h in hs if h["sem_historico"]]
    grandes = [f"{h['exame']}:{c['campo']}" for h in hs for c in h["campos"] if any(a.startswith("mudança") or "crítica" in a for a in c["avisos"])]
    print("\n## Resumo do histórico (só leitura — nada foi liberado)")
    print(f"  Sem resultado anterior: {', '.join(sem_ant) if sem_ant else '(nenhum)'}")
    print(f"  Mudança grande / faixa crítica: {', '.join(grandes) if grandes else '(nenhuma)'}")
    if sem_evolucao is not None:
        txt = ", ".join(sem_evolucao) if sem_evolucao else "(nenhum)"
        print(f"  Sem evolução clínica compatível: {txt}" + (f" — {motivo}" if motivo and sem_evolucao else ""))


def print_notas(z, atend, n, exames, pf=None):
    """Para cada grupo de exame mostra as N notas mais recentes com trecho compatível.
    Devolve (lista de exames sem evolução compatível, motivo). Nunca levanta exceção."""
    exames = [(str(c or "").upper(), nm or "") for c, nm in exames]
    try:
        notas, motivo = notas_clinicas(z, atend, n, pf=pf)
    except Exception as e:
        notas, motivo = [], f"erro ao ler notas clínicas: {e}"
    if not notas:
        print(f"  AVISO: sem evolução clínica compatível ({motivo})")
        return [c for c, _ in exames], motivo
    ult = notas[0]
    print(f"  Notas clínicas lidas: {len(notas)} (mais recente {_fmt_d(ult['dt'])} — {ult['subtipo'] or ult['tipo']})")
    grupos = {}
    for c, nm in exames:
        grupos.setdefault(hist_grupo(c, nm), []).append(c)
    sem = []
    for g, cds in grupos.items():
        rot = ", ".join(dict.fromkeys(cds))
        if g is None:
            print(f"  [{rot}] AVISO: sem evolução clínica compatível (exame sem grupo de palavras-chave)")
            sem.extend(cds); continue
        achou = 0
        def _medica(nt):
            t = _sem_acento(f"{nt['tipo']} {nt['subtipo']}").upper()
            return 0 if ("MEDIC" in t or "UTI" in t) else 1
        for nt in sorted(notas, key=lambda x: (_medica(x), -(x["dt"].timestamp() if x["dt"] else 0))):
            tr, _g = trecho_relevante(nt["texto"], None, grupo=g)
            if not tr:
                continue
            achou += 1
            prof = f" | {nt['profissional']}" if nt["profissional"] else ""
            print(f"  [{g}: {rot}] {_fmt_d(nt['dt'])} | {nt['subtipo'] or nt['tipo']} ({nt['tipo']}){prof}")
            print(f"      {tr}")
            if achou >= max(1, int(n)):
                break
        if not achou:
            print(f"  [{g}: {rot}] AVISO: sem evolução clínica compatível nas últimas {len(notas)} notas")
            sem.extend(cds)
    return sem, ("nenhum trecho compatível nas notas recentes" if sem else None)


def hist_pos_salvar(z, salvos, dias=HIST_DIAS_PADRAO, notas=1):
    """Chamado depois de resultado/hemo/gaso. Nunca bloqueia: erros viram AVISO."""
    if not salvos:
        return
    print("\n== Comparação com o histórico do paciente (só leitura) ==")
    cache, hs = {}, []
    for t, it, vo in salvos:
        try:
            h = historico_exame(z, it, vo, t.atend, dias, cache, nr=t.nr)
            print_historico(h, compacto=True)
            if h["sem_historico"]:
                print(f"    AVISO: sem resultado anterior para {h['exame']}")
            hs.append(h)
        except Exception as e:
            print(f"  AVISO: histórico de {it.get('CD_EXAME')} não consultado ({e}) — o resultado continua salvo")
    atend = salvos[0][0].atend
    pf = next((str(n.get("CD_PESSOA_FISICA")) for t, it, _ in salvos for (_g, n) in [t.nodes.get(it.get("NR_SEQ_PRESCR"), (None, {}))] if n.get("CD_PESSOA_FISICA")), None)
    print("  -- Evolução clínica (PEP)")
    sem, motivo = print_notas(z, atend, notas, [(it.get("CD_EXAME"), it.get("NM_EXAME")) for _, it, _ in salvos], pf=pf)
    hist_resumo_avisos(hs, sem, motivo)


def cmd_historico(z, atend, exames=None, dias=HIST_DIAS_PADRAO, notas=1, as_json=False):
    """Só leitura: valores anteriores + tendência + Δ para os exames do atendimento."""
    filtro = {e.upper() for e in (exames or [])}
    cache = {}
    alvos = []   # (Resultado, item)
    data, telas = abrir_telas(z, atend, write=False)
    for t in telas:
        for it in t.items:
            if it.get("IE_STATUS_ATEND") == 30 and not exame_externo_bloqueado(it) and (not filtro or str(it.get("CD_EXAME", "")).upper() in filtro):
                alvos.append((t, it))
    origem = "em Digitação (30)"
    if not alvos:
        # sem nada em digitação: usa a prescrição liberada mais recente de cada exame
        ini = dt.datetime.now(TZ) - dt.timedelta(days=dias); fim = dt.datetime.now(TZ)
        rows, _ = listar_liberados(z, ini, fim, atend=atend)
        vistos = set()
        for p in sorted({int(r["NR_PRESCRICAO"]) for r in rows}, reverse=True):
            t = Resultado(z, atend, p, write=False).abrir()
            for it in t.items:
                c = str(it.get("CD_EXAME", "")).upper()
                if it.get("IE_STATUS_ATEND") != LIBERADO_STATUS or c in vistos or (filtro and c not in filtro) or exame_externo_bloqueado(it):
                    continue
                vistos.add(c); alvos.append((t, it))
            if filtro and filtro <= vistos:
                break
            if not filtro and alvos:
                break
        origem = "liberado mais recente (40)"
    if not as_json:
        print("HISTÓRICO DO PACIENTE — só leitura (nada é salvo, aprovado ou liberado)")
        print(f"Atendimento {atend} | exames {origem} | janela {dias} dias | horário America/Sao_Paulo")
    if not alvos:
        print("Nenhum exame encontrado para comparar."); return
    hs = []
    pre = prefetch_builds([(t, it["NR_SEQ_PRESCR"]) for t, it in alvos])
    ordem = sorted(alvos, key=lambda x: (x[0].nr, x[1].get("NR_SEQ_PRESCR") or 0))
    vos = {}
    for t, it in ordem:
        if it["NR_SEQ_PRESCR"] in t.nodes:
            vos[(t.nr, it["NR_SEQ_PRESCR"])] = (pre.get((t.nr, it["NR_SEQ_PRESCR"])) or t.build(it["NR_SEQ_PRESCR"]))["ResultVO"]
    num = lambda vo: any(x.get("ieFormatoResultado") in ("V", "DV", "P") for x in vo.get("subExams") or [])
    # séries anteriores (getChartRecords etc.) em paralelo — só leitura; impressão continua na ordem
    hpre = {}
    calc = [(t, it) for t, it in ordem if (t.nr, it["NR_SEQ_PRESCR"]) in vos and num(vos[(t.nr, it["NR_SEQ_PRESCR"])])]
    if len(calc) > 1 and BUILD_WORKERS > 1:
        with ThreadPoolExecutor(max_workers=min(BUILD_WORKERS, len(calc))) as ex:
            futs = {ex.submit(historico_exame, z, it, vos[(t.nr, it["NR_SEQ_PRESCR"])], atend, dias, cache, nr=t.nr):
                    (t.nr, it["NR_SEQ_PRESCR"]) for t, it in calc}
            for f in as_completed(futs):
                try:
                    hpre[futs[f]] = f.result()
                except Exception:
                    pass
    for t, it in ordem:
        if (t.nr, it["NR_SEQ_PRESCR"]) not in vos:
            continue
        vo = vos[(t.nr, it["NR_SEQ_PRESCR"])]
        if not num(vo):
            if not as_json:
                print(f"  {it['CD_EXAME']:<8} {it['NM_EXAME'].strip()[:40]}: exame sem campo numérico — sem comparação")
            continue
        h = hpre.get((t.nr, it["NR_SEQ_PRESCR"])) or historico_exame(z, it, vo, atend, dias, cache, nr=t.nr)
        h["prescricao"] = t.nr
        hs.append(h)
        try:
            av = _ref_avaliar(vo)
        except Exception as e:
            av = {"notas": [f"erro ao avaliar referência: {e}"]}
        h["referencia"] = av
        if not as_json:
            print(f"\n-- prescr {t.nr} | fonte: {h['fonte']}")
            print_historico(h, compacto=False, max_ant=12)
            for rot, k in (("referência: dentro", "dentro"), ("referência: FORA", "fora"),
                           ("referência: DIVERGÊNCIA Tasy × tabela", "divergente"), ("referência: PENDENTE", "pendente"),
                           ("referência: sem faixa", "sem_ref"), ("referência: nota", "notas")):
                if av.get(k):
                    print(f"    {rot}: " + "; ".join(av[k][:6]))
            if h["sem_historico"]:
                print(f"    AVISO: sem resultado anterior para {h['exame']}")
    pf = next((str(n.get("CD_PESSOA_FISICA")) for t, it in alvos for (_g, n) in [t.nodes.get(it.get("NR_SEQ_PRESCR"), (None, {}))] if n.get("CD_PESSOA_FISICA")), None)
    if as_json:
        notas_l, motivo = notas_clinicas(z, atend, notas, pf=pf)
        for nt in notas_l:
            nt["trechos"] = {h["exame"]: trecho_relevante(nt["texto"], h["exame"], h["nome"])[0] for h in hs}
        notas_l = [nt for nt in notas_l if any(nt["trechos"].values())][:max(1, notas) * 3]
        print(json.dumps({"atendimento": atend, "origem": origem, "dias": dias, "exames": hs,
                          "notas": notas_l, "notas_motivo": motivo}, ensure_ascii=False, indent=1, default=str))
        return hs
    print("\n-- Evolução clínica (PEP)")
    sem, motivo = print_notas(z, atend, notas, [(h["exame"], h["nome"]) for h in hs], pf=pf)
    hist_resumo_avisos(hs, sem, motivo)
    return hs



# =====================================================================
# ---------- DB Diagnósticos (portal E-DB) → anexar laudo PDF ----------
# REGRA: um PDF por exame. Cada exame do Tasy recebe SÓ o laudo dele.
# Nunca libera/aprova nada no Tasy: só grava o anexo (RESULT_LABORATORIO,
# IE_FORMATO_TEXTO=3), igual ao clique direito "Anexar exame PDF".
# =====================================================================
EDB_URL = (os.environ.get("DB_URL") or "https://out-prd.diagnosticosdobrasil.com.br/Portal/").rstrip("/") + "/"
EDB_SERV_SOL_PADRAO = "2517530"
EDB_ANON_CSRF = "T6C+9iB49TLra4jEsMeSckDMNhQ="  # token anônimo padrão do OutSystems (público)
# telas/ações do portal (OutSystems Reactive). apiVersion é lida dos bundles JS e guardada em cache.
EDB_ACTIONS = {
    "ValidarServicoSolicitante": ("Common/Login", "Common.Login", "Portal.Common.Login.mvc.js"),
    "DoLogin": ("Common/Login", "Common.Login", "Portal.Common.Login.mvc.js"),
    "Criar2FatoresPadrao": ("Common/Login", "Common.Login", "Portal.Common.Login.mvc.js"),
    "GetServSol": ("Common/Login", "Common.Login", "Portal.Common.Login.mvc.js"),
    "EnviarCodigo2Fatores": ("", "Common.Login", "Portal.controller.js"),
    "GetResultados": ("UI_Pacientes/MeusPacientes", "UI_Pacientes.MeusPacientes", "Portal.UI_Pacientes.MeusPacientes.mvc.js"),
    "GetLaudosPdf": ("UI_Pacientes/MeusPacientes", "UI_Pacientes.MeusPacientes", "Portal.UI_Pacientes.MeusPacientes.mvc.js"),
}
# Sigla do exame no Tasy (CD_EXAME) -> códigos aceitos no DB (CodigoProcedimento).
# Editável: acrescente aqui ou em ~/.config/zion-cli/db_siglas.json  {"TASY": ["DB1", "DB2"]}.
# Sem entrada, usa a própria sigla (TOXG -> TOXG).
DB_SIGLAS = {
    "TOXG": ["TOXG"],
    "TOXM": ["TOXM"],
    "PTUR": ["PTU24"],  # Proteína urinária 24 horas
}

# Tasy: diálogo "Anexar arquivo" (828690) -> WDBPanel ResultLaboratorioWDBP (828695)
TASY_ANEXO = {"table": "RESULT_LABORATORIO", "visao": 77110, "ativacao": 45563, "obj": 828695,
              "campo": "DS_RESULTADO", "formato_pdf": 3}


def db_creds_path():
    return os.path.join(config_dir(), "db_credentials.json")


def db_session_path():
    return os.path.join(config_dir(), "db_session.json")


def _write_private_json(path, data):
    os.makedirs(config_dir(), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _so_digitos(t):
    return re.sub(r"\D", "", str(t or ""))


def _cpf_mascarado(cpf):
    c = _so_digitos(cpf)
    return ("*" * max(0, len(c) - 2) + c[-2:]) if c else "(nenhum)"


def _nome_norm(t):
    t = unicodedata.normalize("NFD", str(t or "").upper())
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    return re.sub(r"[^A-Z ]+", " ", t).split()


def nomes_batem(a, b):
    """Mesmo paciente? Exige os mesmos tokens (ignora acento/caixa/ordem de espaços)."""
    ta, tb = _nome_norm(a), _nome_norm(b)
    return bool(ta) and ta == tb


def db_siglas():
    m = {k.upper(): [x.upper() for x in v] for k, v in DB_SIGLAS.items()}
    extra = _read_json(os.path.join(config_dir(), "db_siglas.json"))
    for k, v in extra.items():
        m[str(k).upper()] = [str(x).upper() for x in (v if isinstance(v, list) else [v])]
    return m


class EDB:
    """Cliente HTTP do portal E-DB (DB Diagnósticos), sem navegador."""

    def __init__(self, verbose=False):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) zion-cli/1.0",
                               "Accept": "application/json", "Content-Type": "application/json; charset=UTF-8"})
        self.verbose = verbose
        self.ncalls = 0
        self._api = None
        self._mv = None
        self._logged = False
        sess = _read_json(db_session_path())
        for c in sess.get("cookies", []):
            self.s.cookies.set(c["name"], c["value"], domain=c.get("domain"), path=c.get("path", "/"))

    # ---------- infra OutSystems ----------
    def _save_session(self):
        _write_private_json(db_session_path(), {
            "saved_at": int(time.time()),
            "cookies": [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path} for c in self.s.cookies]})

    def _csrf(self):
        raw = self.s.cookies.get("nr2Users")
        if raw:
            from urllib.parse import unquote
            m = re.search(r"crf=([^;]+)", unquote(raw))
            if m:
                return m.group(1)
        return EDB_ANON_CSRF

    def _module_version(self, force=False):
        if self._mv and not force:
            return self._mv
        r = self.s.get(EDB_URL + "moduleservices/moduleversioninfo", timeout=30)
        if r.status_code == 403:
            sys.exit("Portal E-DB respondeu 403 (acesso negado) — provável bloqueio de rede. "
                     "Rode o CLI de um computador do hospital ou com outra rede.")
        r.raise_for_status()
        self._mv = r.json()["versionToken"]
        return self._mv

    def _api_versions(self, force=False):
        """Lê apiVersion de cada ação nos bundles JS do portal (cache por versão do módulo)."""
        mv = self._module_version(force=force)
        cache_p = os.path.join(config_dir(), "db_api_cache.json")
        cache = _read_json(cache_p)
        if not force and cache.get("moduleVersion") == mv and all(k in cache.get("api", {}) for k in EDB_ACTIONS):
            self._api = cache["api"]
            return self._api
        info = self.s.get(EDB_URL + "moduleservices/moduleinfo", timeout=60).json()["manifest"]["urlVersions"]
        base = EDB_URL.split("/Portal/")[0]
        api = {}
        for fname in sorted({v[2] for v in EDB_ACTIONS.values()}):
            key = next((k for k in info if k.endswith("/" + fname)), None)
            if not key:
                continue
            # o portal passou a responder 406 se o Accept for so application/json (cabecalho da sessao)
            js = self.s.get(base + key + info[key], headers={"Accept": "*/*"}, timeout=60).text
            for m in re.finditer(r'callServerAction\("(\w+)", "(screenservices/[^"]+)", "([^"]+)"', js):
                api.setdefault(m.group(1), {"url": m.group(2), "ver": m.group(3)})
        falt = [k for k in EDB_ACTIONS if k not in api]
        if falt:
            raise RuntimeError(f"E-DB: não achei estas ações nos bundles do portal: {falt} (o portal mudou?)")
        self._api = api
        try:
            _write_private_json(cache_p, {"moduleVersion": mv, "api": api})
        except OSError:
            pass
        return api

    def call(self, action, inputs, _retry=True):
        api = self._api or self._api_versions()
        a = api[action]
        body = {"versionInfo": {"moduleVersion": self._module_version(), "apiVersion": a["ver"]},
                "viewName": EDB_ACTIONS[action][1], "inputParameters": inputs}
        self.ncalls += 1
        r = self.s.post(EDB_URL + a["url"], json=body, headers={"X-CSRFToken": self._csrf()}, timeout=180)
        if r.status_code == 403:
            sys.exit("Portal E-DB respondeu 403 (acesso negado). Tente de outra rede.")
        try:
            d = r.json()
        except Exception:
            raise RuntimeError(f"E-DB {action}: HTTP {r.status_code} {r.text[:200]}")
        vi = d.get("versionInfo") or {}
        if _retry and (vi.get("hasApiVersionChanged") or vi.get("hasModuleVersionChanged")):
            self._mv = None
            self._api_versions(force=True)
            return self.call(action, inputs, _retry=False)
        if d.get("exception"):
            ex = d["exception"]
            msg = ex.get("message") or ex.get("name") or str(ex)
            raise PermissionError(msg) if ("login" in msg.lower() or "role required" in msg.lower() or ex.get("name") in ("NotRegisteredException", "NotLoggedInException")) else RuntimeError(f"E-DB {action}: {msg}")
        if r.status_code != 200:
            raise RuntimeError(f"E-DB {action}: HTTP {r.status_code}")
        self._save_session()
        return d.get("data") or {}

    # ---------- login ----------
    def login(self, cpf=None, senha=None, serv_sol=None, otp="", salvar=True):
        saved = _read_json(db_creds_path())
        cpf = _so_digitos(cpf or os.environ.get("DB_CPF") or saved.get("cpf"))
        senha = senha or os.environ.get("DB_PASSWORD") or saved.get("password")
        serv_sol = _so_digitos(serv_sol or os.environ.get("DB_SERV_SOL") or saved.get("serv_sol") or EDB_SERV_SOL_PADRAO)
        if not cpf or not senha:
            sys.exit("Faltam CPF/senha do portal DB. Rode: python3 zion.py db-login --cpf CPF --password-stdin")
        ss = "C" + serv_sol
        self.s.cookies.clear()
        self.s.get(EDB_URL + "Login", timeout=30)
        v = self.call("ValidarServicoSolicitante", {"ServSol_Usuario": ss})
        if not v.get("Has_ServSolicitante"):
            sys.exit(f"Serviço solicitante {serv_sol} não aceito pelo portal DB.")
        d = self.call("DoLogin", {"ServSol_Username": ss, "Username": cpf, "Password": senha,
                                  "OTP": otp or "", "Device": "Chrome"})
        if d.get("Precisa2Fatores") and not otp:
            t = self.call("Criar2FatoresPadrao", {"Username": cpf, "ServSol_Username": ss})
            try:
                self.call("EnviarCodigo2Fatores", {"Username": cpf, "ServSol_Username": ss, "OTP": t.get("Token", "")})
            except Exception as e:
                log(f"(aviso: envio do código 2FA: {e})")
            if salvar:
                _write_private_json(db_creds_path(), {"cpf": cpf, "password": senha, "serv_sol": serv_sol})
            sys.exit("O portal DB pediu verificação em 2 fatores e enviou um código. "
                     "Rode de novo: python3 zion.py db-login --otp CODIGO")
        if d.get("IsUsuarioBloqueado"):
            sys.exit("Usuário do portal DB está BLOQUEADO. Desbloqueie pelo portal.")
        if not d.get("HasAcesso"):
            msg = (d.get("Mensagem") or "acesso negado").replace(senha, "***")
            sys.exit(f"Login no portal DB falhou: {msg}")
        self._logged = True
        self._save_session()
        if salvar:
            _write_private_json(db_creds_path(), {"cpf": cpf, "password": senha, "serv_sol": serv_sol})
        log(f"Login DB OK (CPF {_cpf_mascarado(cpf)}, serviço solicitante {serv_sol})")
        return d

    def _auth_call(self, action, inputs):
        try:
            return self.call(action, inputs)
        except PermissionError:
            self.login()
            return self.call(action, inputs)

    # ---------- dados ----------
    def buscar(self, chave, de=None, ate=None):
        """Meus Pacientes: pedidos (com exames) que casam com a chave (pedido, paciente ou atendimento)."""
        di = de.strftime("%Y-%m-%d") if de else "1900-01-01"
        df = (ate or dt.datetime.now(TZ)).strftime("%Y-%m-%d")
        out, pag, tot = [], 1, 1
        while pag <= tot and pag <= 20:
            d = self._auth_call("GetResultados", {
                "Chave": str(chave), "DataInicio": di, "DataFim": df, "SomenteNaoVisualizados": False,
                "AtendimentoVIP": False, "AmostraNobre": False, "SomentePanico": False, "StatusPedidoId": 0,
                "TipoDataBuscaId": 0, "NumeroDaPagina": str(pag), "TipoListaExame": "T", "BuscaDashboard": False,
                "TextList": {"List": [], "EmptyListItem": ""}})
            lst = d.get("RES_Pedido") or {}
            out += lst.get("List", lst) if isinstance(lst, dict) else lst
            tot = int(d.get("TotalPaginas") or 1)
            pag += 1
        return out

    def pdf_exame(self, num_pedido, seq_proc):
        """Baixa o laudo de UM exame (um SeqProcedimento). Retorna bytes do PDF."""
        d = self._auth_call("GetLaudosPdf", {
            "Input": {"Pedidos": {"List": [{"NumeroPedido": str(num_pedido),
                                            "Procedimentos": {"List": [str(seq_proc)]}}]},
                      "Cabecalho": ""},
            "IsTokenValidado": False})
        la = d.get("Laudo") or {}
        info, suc = la.get("Info") or {}, la.get("Sucesso") or {}
        if info.get("Exige2Fatores") and not info.get("TokenValidado"):
            raise RuntimeError("exame com acesso restrito: o portal exige token 2FA para este laudo (baixe pelo portal)")
        b64 = info.get("LaudosPDF") or ""
        if not suc.get("Sucesso") or not b64:
            raise RuntimeError(f"portal não devolveu o PDF: {suc.get('Mensagem') or 'sem laudo'}")
        import base64
        if "," in b64[:100] and b64.startswith("data:"):
            b64 = b64.split(",", 1)[1]
        data = base64.b64decode(b64)
        if not data.startswith(b"%PDF"):
            raise RuntimeError("o portal devolveu algo que não é PDF")
        return data


def _lst(x):
    if isinstance(x, dict) and "List" in x:
        return x["List"] or []
    return x or []


def pdf_texto(data):
    import subprocess, tempfile
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
            f.write(data); f.flush()
            p = subprocess.run(["pdftotext", "-layout", f.name, "-"], capture_output=True, timeout=60)
            return p.stdout.decode("utf-8", "replace")
    except Exception:
        return ""


def checar_pdf(data, paciente, nome_exame, outros_nomes):
    """Confere: nome do paciente e só aquele exame. Retorna (ok, msgs)."""
    txt = pdf_texto(data)
    if not txt.strip():
        return True, ["(aviso: não consegui ler o texto do PDF; conferido só pelo pedido/seq do portal)"]
    msgs, ok = [], True
    m = re.search(r"Paciente:\s*(.+?)(?:\s{2,}|$)", txt, re.M)
    if m:
        if nomes_batem(m.group(1), paciente):
            msgs.append("paciente do PDF confere")
        else:
            ok = False
            msgs.append("ERRO: paciente do PDF não confere com o Tasy")
    else:
        msgs.append("(aviso: não achei 'Paciente:' no PDF)")
    tnorm = " ".join(_nome_norm(txt))
    proprio = " ".join(_nome_norm(nome_exame))
    for o in outros_nomes:
        on = " ".join(_nome_norm(o))
        if on and on not in proprio and on in tnorm:
            ok = False
            msgs.append(f"ERRO: o PDF parece conter outro exame do pedido ({o})")
    return ok, msgs


# ---------- Tasy: anexo de PDF no exame ----------
def _tasy_dsreq(prescr, seq):
    a = TASY_ANEXO
    return {"tipo": "RequisicaoDataSource", "@class": "br.com.wheb.vo.componentes.metaData.RequisicaoDataSource",
            "page": 1, "fieldActivators": {}, "selectFirstRecord": False, "legendDef": {}, "functionVariables": {},
            "tableName": a["table"], "nrSeqVisao": a["visao"], "nrSeqAtivacao": a["ativacao"], "featureCode": 722,
            "tableDescription": f"{a['table']}_722_{a['visao']}_dg", "schematicsObj": a["obj"], "tipoAtivacao": 3,
            "paramsByName": {"_schematicObjCode": a["obj"], "NR_PRESCRICAO": int(prescr), "NR_SEQ_PRESCRICAO": int(seq)},
            "inicioPagina": 1, "qtRegistrosPagina": -1, "qtMaxRegistros": 1, "unificarCountRegistros": True}


def tasy_anexos(z, prescr, seq):
    """Registros de anexo (RESULT_LABORATORIO) do exame — só leitura."""
    d = z.post("DataSourceProvider/getDataSource", [_tasy_dsreq(prescr, seq)])
    return ((d or {}).get("dados") or {}).get("linhasResultSet", [])


def _anexo_nome(row):
    v = str(row.get(TASY_ANEXO["campo"]) or "")
    return v.split("?", 1)[1] if "?" in v else v.rsplit("/", 1)[-1]


def tasy_upload(z, nome, data):
    z.ensure()
    z.ncalls += 1
    h = dict(z.feat); h["Content-Type"] = None
    r = z.s.post(API + "/files", files={"file": (nome, data, "application/pdf")}, headers=h, timeout=120)
    if r.status_code in (401, 403):
        if not z.refresh():
            z.login()
        r = z.s.post(API + "/files", files={"file": (nome, data, "application/pdf")}, headers=h, timeout=120)
    if r.status_code != 200:
        raise RuntimeError(f"upload no Tasy falhou: HTTP {r.status_code} {r.text[:200]}")
    return r.json()[0]


def tasy_apagar_upload(z, path):
    try:
        z.s.delete(API + "/files/deleteFile", params={"file": path}, headers=z.feat, timeout=30)
    except Exception:
        pass


def _tasy_dsreq_painel(z, prescr, seq):
    """Requisição como o WDBPanel do diálogo monta depois de carregar o metadata (MetaDataProvider/
    obterWDBPanelMetaData): o navegador acrescenta allAttributes/ieLibera, que o INSERT usa."""
    req = _tasy_dsreq(prescr, seq)
    m = z.post("MetaDataProvider/obterWDBPanelMetaData", [req]) or {}
    md = m.get("dados") or {}
    if md.get("allAttributes"):
        req["allAttributes"] = md["allAttributes"]
    req["ieLibera"] = bool(md.get("ieLibera"))
    for k, v in (md.get("paramsByName") or {}).items():
        req["paramsByName"].setdefault(k, v)
    return req


def tasy_inserir_anexo(z, prescr, seq, stored):
    req = _tasy_dsreq_painel(z, prescr, seq)
    novo = z.post("WebNativeDataSource/performAction", [req, {"tipo": "dsActionParams", "valor": {"acao": "NEW_RECORD"}}])
    reg = dict(((novo or {}).get("dados") or {}).get("registro") or {})
    # Igual ao onBeforePerform do diálogo 828695 (CorLabF3.js). Lá DT_ATUALIZACAO recebe a *função*
    # getServerDate (não o valor), que o JSON descarta: o navegador NÃO envia DT_ATUALIZACAO e o
    # servidor preenche (sysdate). Fazemos igual.
    reg.pop("DT_ATUALIZACAO", None)
    reg.update({"NR_PRESCRICAO": int(prescr), "NR_SEQ_PRESCRICAO": int(seq), "NM_USUARIO": z.sess.get("nmUsuario") or USER,
                "IE_FORMATO_TEXTO": TASY_ANEXO["formato_pdf"], "IE_COBRANCA": "N", TASY_ANEXO["campo"]: stored})
    # registroOld VAZIO: o detalhe do navegador manda {} num registro novo. Mandar o registro do
    # NEW_RECORD como registroOld (+ records/camposLog) fazia o servidor falhar com
    # "internal SQL database error" (HTTP 500) — causa do erro no primeiro teste real.
    params = {"acao": "INSERT", "shouldClean": True, "isRecording": False, "registro": reg, "registroOld": {},
              "attachedFile": {TASY_ANEXO["campo"]: {"file": stored, "stored": stored,
                                                     "attribute": TASY_ANEXO["campo"], "saveOnBase": False}}}
    d = z.post("WebNativeDataSource/performAction", [req, {"tipo": "dsActionParams", "valor": params}])
    dd = (d or {}).get("dados") or {}
    if str(dd.get("messageType") or "").upper() == "ERROR":
        raise RuntimeError(f"Tasy recusou o anexo: {dd.get('userMessage')}")
    return dd


def tasy_desfazer_anexo(z, prescr, seq):
    """Equivale ao clique direito 'Desfazer exame PDF'."""
    return z.post("CorLabF3/executeProcedure", [S("UNMAKE_EXAM_PDF"), H({
        "NR_PRESCRICAO_P": int(prescr), "NR_SEQ_PRESCR_P": int(seq), "NM_USUARIO_P": z.sess.get("nmUsuario") or USER})])


def _tasy_exames_30(z, atend, de=None, ate=None):
    ini, fim = resolve_de_ate(de, ate, default_days=30)
    data = collect(z, atend, phases=(30,), ini=ini, fim=fim)
    ex = []
    for a in data:
        r = a["row"]
        for e in a["exames"]:
            ex.append({"prescr": r.get("NR_PRESCRICAO"), "seq": e.get("NR_SEQ_PRESCR"),
                       "sigla": str(e.get("CD_EXAME") or "").upper(), "nome": (e.get("DS_PROCEDIMENTO") or "").strip(),
                       "status": e.get("IE_STATUS_ATEND"), "paciente": r.get("NM_PESSOA_FISICA"),
                       "dt": row_dt_prescr(r), "atend": r.get("NR_ATENDIMENTO") or atend})
    return ex, (ini, fim)


def db_casar(edb, tasy_ex, chave=None, pedido=None):
    """Acha no portal os pedidos do paciente e casa cada exame do Tasy com o exame do DB."""
    if not tasy_ex:
        return [], [], None
    paciente = tasy_ex[0]["paciente"]
    chaves = [chave] if chave else []
    if pedido:
        chaves = [pedido]
    if not chaves:
        chaves = [str(tasy_ex[0]["atend"])] + sorted({str(e["prescr"]) for e in tasy_ex}) + [paciente]
    pedidos, usada = [], None
    for c in chaves:
        res = [p for p in edb.buscar(c) if nomes_batem(p.get("NomePaciente"), paciente)]
        if pedido:
            res = [p for p in res if str(p.get("NumPedido")) == str(pedido)]
        if res:
            pedidos, usada = res, c
            break
    mapa = db_siglas()
    pares = []
    for e in tasy_ex:
        aceitas = mapa.get(e["sigla"], [e["sigla"]])
        cands = []
        for p in pedidos:
            for pr in _lst(p.get("Procedimentos")):
                if str(pr.get("CodigoProcedimento") or "").upper() in aceitas:
                    cands.append((p, pr))
        if e["dt"] and len(cands) > 1:
            lim = e["dt"] - dt.timedelta(days=1)
            novos = [c for c in cands if str(c[0].get("DataHoraPedido") or "")[:10] >= lim.strftime("%Y-%m-%d")]
            cands = novos or cands
        pares.append((e, cands))
    return pares, pedidos, usada


def _fmt_db_dt(v):
    s = str(v or "")
    try:
        d = dt.datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
        if s.endswith("Z"):
            d = d.replace(tzinfo=dt.timezone.utc).astimezone(TZ)
        return d.strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return s


def cmd_db_buscar(z, atend, chave=None, pedido=None, de=None, ate=None, as_json=False):
    ex, (ini, fim) = _tasy_exames_30(z, atend, de, ate)
    if not ex:
        print(f"Atendimento {atend}: nenhum exame em Digitação do Resultado (30) entre "
              f"{ini.strftime('%d/%m/%Y')} e {fim.strftime('%d/%m/%Y')}.")
        return
    edb = EDB()
    pares, pedidos, usada = db_casar(edb, ex, chave, pedido)
    out = {"atendimento": atend, "paciente_confere": bool(pedidos), "chave_usada": usada,
           "pedidos_db": [{"pedido": p.get("NumPedido"), "atendimento_db": p.get("NumAtendimento"),
                           "data": _fmt_db_dt(p.get("DataHoraPedido")), "status": p.get("StatusLabel"),
                           "exames": [{"codigo": pr.get("CodigoProcedimento"), "nome": pr.get("NomeProcedimento"),
                                       "status": pr.get("StatusLabel"), "seq": pr.get("SeqProcedimento"),
                                       "pdf": pr.get("PermitidoBaixarLaudo")} for pr in _lst(p.get("Procedimentos"))]}
                          for p in pedidos],
           "tasy": []}
    for e, cands in pares:
        anexos = tasy_anexos(z, e["prescr"], e["seq"])
        out["tasy"].append({"prescricao": e["prescr"], "seq": e["seq"], "sigla": e["sigla"], "status": e["status"],
                            "anexos": [_anexo_nome(a) for a in anexos],
                            "db": [{"pedido": p.get("NumPedido"), "codigo": pr.get("CodigoProcedimento"),
                                    "status": pr.get("StatusLabel"), "pdf": pr.get("PermitidoBaixarLaudo")} for p, pr in cands]})
    if as_json:
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
        return out
    print("DB Diagnósticos × Tasy (só leitura; nada é anexado nem liberado)")
    print(f"Atendimento {atend}: {ex[0]['paciente']}")
    if not pedidos:
        print("Nenhum pedido do DB com o MESMO nome de paciente. Tente --chave PEDIDO_DB ou --chave 'NOME'.")
    for p in out["pedidos_db"]:
        print(f"  DB pedido {p['pedido']} | atend. DB {p['atendimento_db']} | {p['data']} | {p['status']}")
        for x in p["exames"]:
            print(f"     - {x['codigo']}: {x['nome']} [{x['status']}]{'' if x['pdf'] else ' (sem PDF)'}")
    print("Exames do Tasy em Digitação (30):")
    for t in out["tasy"]:
        db = ", ".join(f"{d['codigo']}@{d['pedido']} [{d['status']}]" for d in t["db"]) or "SEM correspondente no DB"
        anx = f" | anexo: {', '.join(t['anexos'])}" if t["anexos"] else " | sem anexo"
        print(f"  prescr {t['prescricao']} seq {t['seq']} {t['sigla']} → {db}{anx}")
    return out


def cmd_db_anexar(z, atend, exames=None, dry=False, substituir=False, chave=None, pedido=None,
                  de=None, ate=None, salvar_pdf=None):
    print("ANEXAR LAUDO DB → Tasy: um PDF por exame, sem liberar." + (" (dry-run: nada é gravado no Tasy)" if dry else ""))
    ex, (ini, fim) = _tasy_exames_30(z, atend, de, ate)
    if exames:
        want = {s.upper() for s in exames}
        ex = [e for e in ex if e["sigla"] in want]
    if not ex:
        sys.exit(f"Nenhum exame em Digitação (30) para anexar no atendimento {atend}"
                 + (f" com {', '.join(exames)}" if exames else "") + ".")
    edb = EDB()
    pares, pedidos, usada = db_casar(edb, ex, chave, pedido)
    if not pedidos:
        sys.exit("Não achei no portal DB pedido com o MESMO nome do paciente do Tasy. "
                 "Use --chave PEDIDO_DB (ou o nome) e confira com db-buscar.")
    ok_n = err_n = 0
    for e, cands in pares:
        tag = f"prescr {e['prescr']} seq {e['seq']} {e['sigla']}"
        # sorologia/exame externo: anexar o PDF é permitido (só a digitação de valores é bloqueada)
        if e["status"] != 30:
            print(f"  {tag}: PULADO, status {e['status']} (só anexo em Digitação 30)"); continue
        if not cands:
            print(f"  {tag}: SEM exame correspondente no DB — nada feito"); err_n += 1; continue
        if len({(p.get('NumPedido'), pr.get('SeqProcedimento')) for p, pr in cands}) > 1:
            print(f"  {tag}: AMBÍGUO no DB ({', '.join(str(p.get('NumPedido')) for p, _ in cands)}); use --pedido"); err_n += 1; continue
        p, pr = cands[0]
        if not pr.get("PermitidoBaixarLaudo"):
            print(f"  {tag}: DB {pr.get('CodigoProcedimento')} ainda sem laudo ({pr.get('StatusLabel')}) — nada feito"); err_n += 1; continue
        anexos = tasy_anexos(z, e["prescr"], e["seq"])
        if anexos and not substituir:
            print(f"  {tag}: já tem anexo ({', '.join(_anexo_nome(a) for a in anexos)}); use --substituir para trocar"); continue
        try:
            data = edb.pdf_exame(p.get("NumPedido"), pr.get("SeqProcedimento"))
        except Exception as x:
            print(f"  {tag}: falha ao baixar PDF do DB: {x}"); err_n += 1; continue
        outros = [o.get("NomeProcedimento") for o in _lst(p.get("Procedimentos")) if o.get("SeqProcedimento") != pr.get("SeqProcedimento")]
        ok, msgs = checar_pdf(data, e["paciente"], pr.get("NomeProcedimento"), outros)
        nome_arq = f"{e['sigla']}_DB{p.get('NumPedido')}.pdf"
        if salvar_pdf:
            os.makedirs(salvar_pdf, exist_ok=True)
            with open(os.path.join(salvar_pdf, nome_arq), "wb") as f:
                f.write(data)
        print(f"  {tag} ← DB pedido {p.get('NumPedido')} {pr.get('CodigoProcedimento')} ({len(data)//1024} KB): {'; '.join(msgs)}")
        if not ok:
            print("     NÃO anexado (conferência do PDF falhou)."); err_n += 1; continue
        if dry:
            acao = "desfazer anexo atual + " if anexos else ""
            print(f"     dry-run: {acao}upload {nome_arq} → RESULT_LABORATORIO (IE_FORMATO_TEXTO=3) do seq {e['seq']}")
            ok_n += 1; continue
        stored = None
        try:
            if anexos:
                tasy_desfazer_anexo(z, e["prescr"], e["seq"])
                if tasy_anexos(z, e["prescr"], e["seq"]):
                    raise RuntimeError("não consegui remover o anexo anterior")
            stored = tasy_upload(z, nome_arq, data)
            tasy_inserir_anexo(z, e["prescr"], e["seq"], stored)
        except Exception as x:
            if stored:
                tasy_apagar_upload(z, stored)
            print(f"     ERRO ao anexar: {x}"); err_n += 1; continue
        # releitura: exatamente 1 anexo, com este arquivo, e exame ainda em 30
        rb = tasy_anexos(z, e["prescr"], e["seq"])
        st = next((x["status"] for x in _tasy_exames_30(z, atend, de, ate)[0]
                   if x["prescr"] == e["prescr"] and x["seq"] == e["seq"]), None)
        bom = len(rb) == 1 and nome_arq in str(rb[0].get(TASY_ANEXO["campo"]) or "")
        quando = (rb[0].get("DT_ATUALIZACAO") or {}).get("value") if rb else None
        hh = instant_to_local(quando).strftime("%H:%M") if quando and instant_to_local(quando) else "?"
        print(f"     {'OK' if bom else 'ATENÇÃO'}: {len(rb)} anexo(s) no exame ({', '.join(_anexo_nome(a) for a in rb)}) "
              f"às {hh} (horário de Brasília); status {st} (não liberado)")
        ok_n += bom; err_n += (not bom)
    print(f"\nResumo: {ok_n} exame(s) {'prontos (dry-run)' if dry else 'anexados'}, {err_n} com problema. Nada foi liberado.")


def cmd_db_login(cpf=None, password_stdin=False, serv_sol=None, otp=None):
    saved = _read_json(db_creds_path())
    senha = None
    if password_stdin:
        senha = sys.stdin.read().rstrip("\r\n")
        if not senha:
            sys.exit("Senha vazia no stdin.")
    cpf = cpf or os.environ.get("DB_CPF") or saved.get("cpf")
    if not cpf and _is_tty():
        cpf = input("CPF do portal DB: ").strip()
    if not senha and not os.environ.get("DB_PASSWORD") and not (otp and saved.get("password")):
        if _is_tty():
            senha = getpass.getpass("Senha do portal DB: ")
        elif not saved.get("password"):
            sys.exit("Sem senha: use --password-stdin ou DB_PASSWORD.")
    EDB().login(cpf=cpf, senha=senha, serv_sol=serv_sol, otp=otp or "", salvar=True)
    print(f"Credenciais do portal DB salvas em {db_creds_path()} (permissão 600).")


# =====================================================================
# ---------- Trabalho em lote: vários atendimentos em paralelo ----------
# Cada atendimento roda num subprocesso próprio deste mesmo zion.py (sessão
# própria carregada do session.json salvo; renovação/login sob trava de arquivo).
# A saída de cada atendimento é capturada e impressa em bloco, nunca intercalada.
# =====================================================================
LOTE_WORKERS = 4
LOTE_TIMEOUT = 20 * 60           # s por atendimento
LOTE_CONF_VALIDADE_MIN = 60      # conferência mais velha que isto não serve para liberar
_PRINT_LOCK = __import__("threading").Lock()


def preparar_sessao(z):
    """Garante UMA sessão válida antes de abrir os workers (login só se a salva expirou)."""
    z.ensure()
    if time.time() > z.sess.get("access_exp", 0) - 300:   # pouco tempo de token: renova já, uma vez
        with z._sess_lock():
            if not z._reload_if_newer() and not z.refresh():
                z.login()
    # sonda barata: token válido mas sessão encerrada no servidor (outro login) -> avisa uma vez, sem logar sozinho
    try:
        r = z.s.get(API + "/user/data", timeout=30)
    except Exception:
        return
    if r.status_code in (401, 403):
        if z.refresh() and z.s.get(API + "/user/data", timeout=30).status_code not in (401, 403):
            return
        sys.exit("A sessão salva do Tasy foi encerrada no servidor (provável login em outro lugar). "
                 "Rode `python3 zion.py login` (isso derruba a outra sessão aberta) e repita o comando em lote.")


def _argv_base(cli_user=None):
    a = [sys.executable, os.path.abspath(__file__)]
    if cli_user:
        a += ["--user", cli_user]
    return a


def _rodar_job(chave, cmds, cli_user=None):
    """cmds: lista de argv (sem o python/zion.py) rodados em sequência para UM atendimento."""
    t0 = time.time(); out, err, rcs = [], [], []
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    for argv in cmds:
        try:
            p = subprocess.run(_argv_base(cli_user) + [str(x) for x in argv], capture_output=True, text=True,
                               timeout=LOTE_TIMEOUT, env=env, stdin=subprocess.DEVNULL)
            out.append(p.stdout); err.append(p.stderr); rcs.append(p.returncode)
        except subprocess.TimeoutExpired as e:
            out.append((e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or ""))
            err.append(f"TEMPO ESGOTADO ({LOTE_TIMEOUT}s) em: {' '.join(map(str, argv))}\n"); rcs.append(124)
        except Exception as e:
            out.append(""); err.append(f"ERRO ao iniciar {' '.join(map(str, argv))}: {e}\n"); rcs.append(1)
    return {"chave": chave, "rc": max(rcs) if rcs else 0, "rcs": rcs, "out": "".join(out), "err": "".join(err),
            "seg": time.time() - t0}


def _ultima_linha(txt):
    ls = [l.strip() for l in (txt or "").splitlines() if l.strip()]
    return ls[-1][:160] if ls else ""


def rodar_paralelo(jobs, workers=LOTE_WORKERS, cli_user=None, imprimir=True, rotulo="AT"):
    """jobs: [(chave, [argv, ...])]. Imprime cada atendimento em bloco ao terminar. Devolve {chave: res}."""
    res = {}
    workers = max(1, min(int(workers or LOTE_WORKERS), len(jobs) or 1))
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_rodar_job, k, cmds, cli_user): k for k, cmds in jobs}
        for f in as_completed(futs):
            k = futs[f]
            try:
                r = f.result()
            except Exception as e:   # nunca derruba os outros
                r = {"chave": k, "rc": 1, "rcs": [1], "out": "", "err": f"ERRO: {e}\n", "seg": 0.0}
            res[k] = r
            if imprimir:
                with _PRINT_LOCK:
                    st = "ok" if r["rc"] == 0 else f"FALHOU (código {r['rc']})"
                    print(f"\n{'=' * 22} {rotulo} {k} — {st} — {r['seg']:.1f}s {'=' * 22}", flush=True)
                    if r["out"].strip():
                        print(r["out"].rstrip(), flush=True)
                    e_txt = "\n".join(l for l in r["err"].splitlines() if l.strip())
                    if e_txt:
                        print("[stderr] " + e_txt.replace("\n", "\n[stderr] "), flush=True)
    res["_total_seg"] = time.time() - t0
    res["_workers"] = workers
    return res


def resumo_paralelo(res, chaves, titulo, linha=None):
    print(f"\n## Resumo — {titulo} ({len(chaves)} atendimento(s), {res.get('_workers')} em paralelo, "
          f"{res.get('_total_seg', 0):.1f}s no total; soma sequencial {sum(res[k]['seg'] for k in chaves if k in res):.1f}s)")
    ok = [k for k in chaves if k in res and res[k]["rc"] == 0]
    bad = [k for k in chaves if k not in res or res[k]["rc"] != 0]
    for k in chaves:
        r = res.get(k)
        if not r:
            print(f"  AT {k}: não rodou"); continue
        txt = linha(r) if linha else _ultima_linha(r["out"])
        if r["rc"] != 0:
            txt = f"FALHOU: {_ultima_linha(r['err']) or txt}"
        print(f"  AT {k}: {txt} ({r['seg']:.1f}s)")
    print(f"  OK: {len(ok)} | falhas: {len(bad)}" + (f" ({', '.join(map(str, bad))})" if bad else ""))
    return ok, bad


def cmd_multi(z, a, comando, atends):
    """ler / historico / digitacao / conferir com vários atendimentos (paralelo, saída agrupada)."""
    atends = list(dict.fromkeys(int(x) for x in atends))
    jobs = []
    for at in atends:
        if comando == "ler":
            argv = ["ler", at]
        elif comando == "historico":
            argv = ["historico", at, "--dias", a.dias, "--notas", a.notas] + [x for e in (a.exame or []) for x in ("--exame", e)]
            if a.as_json:
                argv.append("--json")
        elif comando == "digitacao":
            argv = ["digitacao", at] + (["--dry-run"] if a.dry_run else []) + (["--desde", a.desde] if a.desde else [])
            argv += (["--de", a.de] if a.de else []) + (["--ate", a.ate] if a.ate else [])
        elif comando == "conferir":
            argv = ["conferir", "--at", at, "--dias", a.dias] + (["--de", a.de] if a.de else []) + (["--ate", a.ate] if a.ate else [])
            argv += (["--json"] if a.as_json else []) + (["--sem-historico"] if a.sem_historico else [])
        else:
            raise ValueError(comando)
        jobs.append((at, [argv]))
    preparar_sessao(z)
    print(f"{comando.upper()} EM LOTE — {len(atends)} atendimento(s), até {min(a.workers, len(atends))} em paralelo"
          + (" (dry-run: nada é enviado)" if getattr(a, "dry_run", False) else ""))
    res = rodar_paralelo(jobs, a.workers, a.cli_user)

    def linha(r):
        o = r["out"]
        if comando == "digitacao":
            m = re.findall(r"^(Total: .*|Nada a fazer.*|Nenhuma linha encontrada.*)$", o, re.M)
            return m[-1] if m else _ultima_linha(o)
        if comando == "ler":
            n = len(re.findall(r"^\s{2}\S+\s+seq ", o, re.M))
            return f"{n} exame(s) lido(s)" if n else _ultima_linha(o)
        if comando == "historico":
            m = re.findall(r"^\s*(Sem resultado anterior:.*|Mudança grande.*)$", o, re.M)
            return " | ".join(m) if m else _ultima_linha(o)
        return _ultima_linha(o)
    ok, bad = resumo_paralelo(res, atends, comando, linha)
    if bad:
        raise SystemExit(1)


# ---------- arquivo de lote ----------
HEMO_OPTS = ("rbc", "hgb", "hct", "vcm", "hcm", "chcm", "rdw", "wbc", "neu", "lym", "mon", "eos", "bas", "plt", "vpm")


def ler_lote(path):
    """JSON (ou YAML, se PyYAML estiver instalado). Formato:
    {"atendimentos": [{"at": 123, "exames": ["TGO=20.7", "BILI.total=0.64"],
                       "hemo": {"rbc": "4.5", ...}, "gaso": {"ph": "7.35", ..., "obs": "..."},
                       "forcar": false, "pep_ok": ["HIV"]}]}"""
    txt = open(path, encoding="utf-8").read()
    if path.lower().endswith((".yml", ".yaml")):
        try:
            import yaml
        except ImportError:
            sys.exit("Arquivo YAML precisa do PyYAML (pip install pyyaml) — ou use JSON.")
        d = yaml.safe_load(txt)
    else:
        d = json.loads(txt)
    lista = d if isinstance(d, list) else (d or {}).get("atendimentos")
    if not isinstance(lista, list) or not lista:
        sys.exit(f"{path}: esperava {{\"atendimentos\": [...]}} com pelo menos um atendimento")
    gaso_ok = {o for _, o, _ in GASO_FIELDS} | {"obs"}
    out, vistos, erros = [], set(), []
    for i, e in enumerate(lista, 1):
        if not isinstance(e, dict):
            erros.append(f"item {i}: não é objeto"); continue
        try:
            at = int(e.get("at") or e.get("atendimento"))
        except (TypeError, ValueError):
            erros.append(f"item {i}: falta 'at' (número do atendimento)"); continue
        if at in vistos:
            erros.append(f"item {i}: atendimento repetido"); continue
        vistos.add(at)
        ex = e.get("exames") or []
        if isinstance(ex, dict):
            ex = [f"{k}={v}" for k, v in ex.items()]
        ex = [str(x).strip() for x in ex]
        for x in ex:
            if "=" not in x:
                erros.append(f"AT {at}: exame {x!r} sem '=' (use SIGLA=valor ou SIGLA.campo=valor)")
        hemo = e.get("hemo") or None
        if hemo:
            hemo = {str(k).lower(): str(v) for k, v in hemo.items()}
            falta = [o for o in HEMO_OPTS if o not in hemo]; sobra = [k for k in hemo if k not in HEMO_OPTS]
            if falta or sobra:
                erros.append(f"AT {at}: hemo " + (f"faltando {falta} " if falta else "") + (f"desconhecido {sobra}" if sobra else ""))
        gaso = e.get("gaso") or None
        if gaso:
            gaso = {str(k).lower(): str(v) for k, v in gaso.items()}
            sobra = [k for k in gaso if k not in gaso_ok]
            if sobra:
                erros.append(f"AT {at}: gaso campo desconhecido {sobra} (aceitos: {', '.join(sorted(gaso_ok))})")
        out.append({"at": at, "exames": ex, "hemo": hemo, "gaso": gaso, "forcar": bool(e.get("forcar")),
                    "pep_ok": [str(x).upper().strip() for x in (e.get("pep_ok") or [])]})
    if erros:
        sys.exit("Arquivo de lote inválido:\n  " + "\n  ".join(erros))
    return out


def _siglas_lote(e):
    """Siglas que o arquivo cobre para este atendimento (para conferir/liberar)."""
    s = [x.split("=", 1)[0].split(".", 1)[0].strip().upper() for x in e["exames"]]
    if e["hemo"]:
        s.append(HEMO_SIGLA)
    if e["gaso"]:
        s.append("@GASO")
    return list(dict.fromkeys(s))


def conf_path(path):
    return path + ".conferencia.json"


_ALERTA_DIGITAR = ("VERIFICAR", "DIVERGÊNCIA", "não lançado", "não existe em Digitação", "não está em Digitação",
                   "não sobrescrevi", "falhou", "ERRO", "Traceback", "bloqueado", "AVISO", "abortado", "ignorado")


def lote_digitacao(z, a, itens):
    jobs = [(e["at"], [["digitacao", e["at"]] + (["--dry-run"] if a.dry_run else [])]) for e in itens]
    preparar_sessao(z)
    print(f"LOTE etapa 1 — colocar em Digitação: {len(jobs)} atendimento(s)" + (" (dry-run)" if a.dry_run else ""))
    res = rodar_paralelo(jobs, a.workers, a.cli_user)
    def linha(r):
        m = re.findall(r"^(Total: .*|Nada a fazer.*|Nenhuma linha encontrada.*)$", r["out"], re.M)
        return m[-1] if m else _ultima_linha(r["out"])
    return resumo_paralelo(res, [e["at"] for e in itens], "etapa 1: em Digitação", linha)


def lote_digitar(z, a, itens):
    jobs = []
    for e in itens:
        hemo, gaso = e["hemo"], e["gaso"]
        if hemo and gaso:
            hemo, gaso, msgs = hgb_hct_max_lote(hemo, gaso)
            if msgs:
                print(f"AT {e['at']}: HGB/HCT unificados (maior valor das tiras): " + "; ".join(msgs))
        cmds, extra = [], (["--dry-run"] if a.dry_run else []) + (["--forcar"] if e["forcar"] else []) + ["--sem-historico"]
        if e["exames"]:
            cmds.append(["resultado", e["at"]] + [x for v in e["exames"] for x in ("--exame", v)] + extra)
        if hemo:
            cmds.append(["hemo", e["at"]] + [x for o in HEMO_OPTS for x in ("--" + o, hemo[o])] + extra)
        if gaso:
            cmds.append(["gaso", e["at"]] + [x for k, v in gaso.items() for x in ("--" + k, v)] + extra)
        if cmds:
            jobs.append((e["at"], cmds))
    if not jobs:
        print("Nada para digitar no arquivo."); return [], []
    preparar_sessao(z)
    print(f"LOTE etapa 2 — digitar resultados (sem histórico; conferência é a etapa 3): {len(jobs)} atendimento(s)"
          + (" (dry-run: nada é enviado)" if a.dry_run else ""))
    res = rodar_paralelo(jobs, a.workers, a.cli_user)
    def linha(r):
        alertas = [l.strip() for l in r["out"].splitlines() if any(w in l for w in _ALERTA_DIGITAR)]
        salvos = len(re.findall(r": salvo ", r["out"])) + len(re.findall(r"\[dry-run\]", r["out"]))
        return (f"{salvos} exame(s) {'simulado(s)' if a.dry_run else 'salvo(s) e relido(s) ok'}"
                + (f" | ATENÇÃO: {' / '.join(x[:110] for x in alertas[:4])}" if alertas else ""))
    return resumo_paralelo(res, [k for k, _ in jobs], "etapa 2: digitar", linha)


# --- conferência (etapa 3): uma execução interna por atendimento ---
_NEUTROS = ("naoreagente", "negativo", "negativa", "ausente", "ausentes", "naodetectado", "naodetectavel", "normal")
_POSITIVOS = ("reagente", "positivo", "positiva", "presente", "detectado", "detectavel")

# Listas de siglas da regra de liberação (lote conferir / lote liberar).
# Mantenha em sincronia com README.md, AGENTS.md e CLAUDE.md.
#
# Testes rápidos, tipagens e Coombs: só liberam com resultado anterior igual
# (classe COERENTE) ou com pep_ok (a IA atesta que leu o trecho do PEP e ele
# confirma). NÃO REAGENTE / Negativo NÃO liberam sozinhos. Sorologias externas
# (TOXG, HBSAG, HIV1/2, … em EXAMES_EXTERNOS_BLOQUEADOS) só são liberáveis com --externo-ok SIGLA, laudo anexado e pedido explícito.
SIGLAS_TR_TIPAGEM = frozenset({
    "HIV",            # teste rápido HIV (≠ HIV1/2, sorologia externa)
    "VDRL",           # VDRL
    "TRS", "TRSIF",   # teste rápido de sífilis
    "TRTOXO",         # teste rápido toxo (≠ TOXG/TOXM)
    "TRHBS", "TRHCV", # testes rápidos de hepatite B e C (≠ HBSAG/HCV)
    "GP-TIP", "TIP", "ABO",  # tipagem ABO/Rh
    "COOI", "COOD", "CI", "CD",  # Coombs indireto/direto
})
# Prefixos/nomes extra: sigla começando com TR (outros testes rápidos) e nomes
# com "teste rapido", "tipagem", "coombs", "fator rh", "grupo/tipo sanguineo".
_TR_TIPAGEM_NOME = ("teste rapido", "tipagem", "coombs", "fator rh",
                    "grupo sangu", "tipo sanguineo", "vdrl", "sifilis")

# Hemograma, gasometria e bioquímica: dentro da referência → DENTRO_REFERENCIA
# (liberável sem histórico/PEP). Fora da referência ou incoerente → só digitado.
# GASO_SIGLAS (GASO, GASA, GASV, GAS) entra pelo mesmo critério.
SIGLAS_HEMO = frozenset({"HC", "HB", "HT", "PLQ", "PLT", "RET"})
SIGLAS_BIOQUIMICA = frozenset({
    "CREA", "UREA", "CLCR", "CRU", "MICRO", "PTUR", "PTU24", "AURS", "URN1", "EAS",
    "NA+", "K+", "MG+", "CA", "CAI", "CAIO", "P", "FOSF", "CL", "CL-",
    "TGO", "TGP", "BILI", "BT", "BD", "FA", "GGT", "ALB", "AMIL", "LIP", "DHL",
    "PCR", "PCRP", "VHS", "PCT", "LAC", "LACT",
    "GLI", "GLIC", "GLICO", "HBA1C",
    "TAP", "TTPA", "RNI", "FIB", "DDIM", "COAG",
})


def _campo_resultado(x):
    nm = (x.get("nmExame") or "").strip(); sl = _slug(nm)
    if not nm or sl.startswith(("observ", "idade")) or x.get("visible") is False and x.get("lineNumber") is None:
        return None
    return nm, sl


def _qual_tipo(vs):
    if "naorealizado" in vs:
        return "naorealizado"
    if any(n in vs for n in _NEUTROS):
        return "neutro"
    if any(p in vs for p in _POSITIVOS):
        return "positivo"
    return None


def _eh_tipagem(sl):
    return sl in ("abo", "rh", "rhd") or any(k in sl for k in ("tiposanguineo", "fatorrh", "gruposanguineo", "fatorrhd"))


def exige_confirmacao_liberacao(cd, nm=""):
    """True se o exame é teste rápido, tipagem ou Coombs: só libera com histórico igual ou pep_ok."""
    c = str(cd or "").upper().strip()
    n = _sem_acento(nm or "").lower()
    if c in SIGLAS_HEMO or c in GASO_SIGLAS or c in SIGLAS_BIOQUIMICA:
        return False
    if c in SIGLAS_TR_TIPAGEM or (c.startswith("TR") and c not in EXAMES_EXTERNOS_BLOQUEADOS):
        return True
    if any(k in n for k in _TR_TIPAGEM_NOME):
        return True
    return False


def _qual_equiv(a, b):
    """Compara qualitativos: mesmo texto (slug) ou mesma polaridade (NÃO REAGENTE ≈ Negativo).
    Não usa substring crua: 'reagente' está contido em 'nao reagente'."""
    sa, sb = _slug(a), _slug(b)
    if not sa or not sb:
        return False
    if sa == sb:
        return True
    ta, tb = _qual_tipo(sa), _qual_tipo(sb)
    return bool(ta and tb and ta == tb and ta != "naorealizado")


def _vo_qualitativos(vo):
    """{slug_campo: (nome, valor)} dos campos qualitativos com valor (ignora observ/idade/não realizado)."""
    out = {}
    for x in (vo or {}).get("subExams") or []:
        c = _campo_resultado(x)
        if not c:
            continue
        nm, sl = c
        v = sub_val(x)
        if v in (None, "") or isinstance(v, float):
            continue
        if _qual_tipo(_slug(v)) == "naorealizado":
            continue
        out[sl] = (nm, str(v).strip())
    return out


def _hist_qual_avaliar(vo, anteriores):
    """Compara qualitativos atuais com lista de dicts anteriores (antigo→recente).
    Devolve (hist_ok, incoerencias, linhas_texto). hist_ok só se TODOS os campos
    atuais tiverem um anterior equivalente."""
    atual = _vo_qualitativos(vo)
    if not atual or not anteriores:
        return False, [], []
    prev = None
    for ant in reversed(list(anteriores)):
        if any(k in ant for k in atual):
            prev = ant
            break
    if not prev:
        return False, [], []
    incoer, txt, matched = [], [], 0
    for sl, (nm, v) in atual.items():
        if sl not in prev:
            continue
        _nm, pv = prev[sl]
        txt.append(f"{nm}: {v} (último {pv})")
        if _qual_equiv(v, pv):
            matched += 1
        else:
            incoer.append(f"{nm}: atual {v} ≠ anterior {pv}")
    return (not incoer) and matched == len(atual), incoer, txt


def _hist_qual_anteriores(z, atend, cd, nr_atual, dias, cache, limite_presc=HIST_FALLBACK_MAX):
    """Qualitativos de exames liberados anteriores no mesmo atendimento (antigo→recente). Só leitura."""
    ini = dt.datetime.now(TZ) - dt.timedelta(days=dias)
    fim = dt.datetime.now(TZ)
    try:
        rows, _ = listar_liberados(z, ini, fim, atend=atend)
    except Exception:
        return []
    prs = sorted({int(r["NR_PRESCRICAO"]) for r in rows
                  if r.get("NR_PRESCRICAO") and int(r["NR_PRESCRICAO"]) != int(nr_atual)})
    out, abertas = [], 0
    for p in prs:
        if abertas >= limite_presc:
            break
        info = _presc_info(z, p, cache)
        it = _item_do_exame(info, None, cd)
        if not it or it.get("IE_STATUS_ATEND") != LIBERADO_STATUS:
            continue
        try:
            t = Resultado(z, atend, p, write=False).abrir()
            if it["NR_SEQ_PRESCR"] not in t.nodes:
                continue
            vo = t.build(it["NR_SEQ_PRESCR"])["ResultVO"]
        except Exception:
            continue
        abertas += 1
        q = _vo_qualitativos(vo)
        if q:
            out.append(q)
    return out


# ---------- tabela de referência do laboratório (DB Diagnósticos): referencias.json ----------
# Regra (conferência usada por liberar / lote conferir / historico):
#  - Tasy tem faixa numérica no campo (qtMinima/qtMaxima ou prMinimo/prMaximo) E a tabela tem faixa
#    para o sexo/idade: vale a TABELA (regra global); a do Tasy fica só informativa (nota se divergir).
#    REF_DIVERGENTE não é mais gerado.
#  - Tasy sem faixa: usa a tabela.
#  - Tabela sem faixa para o sexo/idade (ou sexo/idade desconhecidos): usa a do Tasy; sem nenhuma -> SEM_REFERENCIA.
#    Exceção: entrada com "prioridade": "tabela" (creatinina, hemograma) -> SEM_REFERENCIA nesse caso.
#  - Unidade do Tasy diferente da tabela: a tabela é ignorada naquele campo (avisado).
REFERENCIAS_ARQ = os.path.join(os.path.dirname(os.path.realpath(__file__)), "referencias.json")
_REF_TAB = None
_REF_FONTE = None   # caminho do referencias.json usado, ou "EMBUTIDA"
_REF_SUB_IGNORAR = ("observ", "idade", "etfg", "filtracao", "volume", "fracoes")
# Valor 0 sem faixa: só estes campos auxiliares são tratados como vazios (ignorados). Qualquer outro 0
# sem referência (eosinófilos, bastonetes, plaquetas, HCO3, Hct...) continua bloqueando (SEM_REFERENCIA).
_CAMPO_AUX_ZERO = ("volume", "diurese", "peso", "altura", "idade", "tempodecoleta", "periodo", "24h", "24horas")
# Hemograma: células que normalmente são 0 (0 = normal mesmo sem faixa no Tasy)
_CELULAS_ZERO_NORMAL = ("blasto", "promielocito", "mielocito", "metamielocito", "atipico", "prolinfocito",
                        "imatura", "reativo")
# EAS (URN1): campo simples -> campo (x1000) do mesmo par (o simples é cópia de exibição)
_EAS_PAR_SIMPLES = {"celulasepiteliais": "celulasepiteliaisx1000", "leucocitospiocitos": "leucocitosx1000",
                    "hemacias": "hemaciasx1000"}
_UNID_RE = re.compile(r"(?<![a-z])(mg/dl|mg/l|g/dl|g/l|u/l|ui/l|mmol/l|meq/l|ug/dl|mcg/dl|µg/dl)")


# Cópia embutida do referencias.json (fallback se o arquivo não for achado). Ao editar o
# referencias.json rode `python3 zion.py referencias --embutir` e faça commit dos DOIS arquivos.
# >>> REFERENCIAS_EMBUTIDAS
_REF_EMBUTIDA_JSON = '{"_leia":["Tabela de referência do laboratório (DB Diagnósticos) usada pela conferência (liberar, lote conferir, historico).","Cada exame: siglas (CD_EXAME do Tasy), nomes (palavras do nome do exame, sem acento/espaço), campo (palavras do nome do campo; vazio = campo principal),","excluir (palavras que impedem o uso: urina, clearance...), gaso (nome do campo dentro da gasometria), unidade e equivalentes, faixas.","Faixa: sexo M/F (omitido = ambos), de/ate = idade na coleta, \'Nd\' dias, \'Nm\' meses, \'Na\' anos completos; de inclusivo, ate EXCLUSIVO (omitido = sem limite).","min/max inclusivos; min_excl/max_excl true = estrito (\'Inferior a X\' -> max X, max_excl true; \'Superior a X\' -> min X, min_excl true).","material: so para lactato (venoso/arterial). Sem faixa para o sexo/idade do paciente = SEM_REFERENCIA (nao libera).","Tasy e tabela com faixa: vale SEMPRE a tabela (Tasy so informativo). prioridade: \\"tabela\\" = alem disso, sem faixa na tabela (sexo/idade desconhecidos) = SEM_REFERENCIA em vez de usar o Tasy.","Hemograma (HC): entradas hc_*; campo_unidade = só vale para campo com essa unidade (separa % de absoluto); so_siglas = não casa pelo nome do exame; escala \\"mil\\" = faixa em milhares e valor >= 1000 é dividido por 1000; \\"abs\\" = faixa absoluta e valor < 2000 é multiplicado por 1000 (plaquetas gravadas em mil)."],"exames":[{"id":"acido_urico","nome":"Ácido úrico","siglas":["AURS","ACURI","AU","URIC"],"nomes":["acidourico"],"excluir":["urina","24h","24horas","volume"],"campo":[],"unidade":"mg/dL","faixas":[{"sexo":"M","min":4.4,"max":7.6},{"sexo":"F","min":2.3,"max":6.6}]},{"id":"ureia","nome":"Ureia","siglas":["UREA","URE","UREIA"],"nomes":["ureia"],"excluir":["urina","24h","24horas","clearance","depuracao"],"campo":[],"unidade":"mg/dL","faixas":[{"de":"0d","ate":"1a","min":9,"max":41},{"de":"1a","ate":"18a","min":11,"max":39},{"de":"18a","ate":"61a","min":13,"max":43},{"de":"61a","ate":"91a","min":17,"max":49},{"de":"91a","min":21,"max":66}]},{"id":"creatinina","nome":"Creatinina","siglas":["CREA","CRE"],"nomes":["creatinina"],"excluir":["urina","24h","24horas","clearance","depuracao","creatinofosfoquinase"],"campo":[],"unidade":"mg/dL","prioridade":"tabela","faixas":[{"sexo":"M","de":"0d","ate":"5d","min":0.3,"max":1.0},{"sexo":"M","de":"5d","ate":"4a","min":0.2,"max":0.4},{"sexo":"M","de":"4a","ate":"12a","min":0.3,"max":0.7},{"sexo":"M","de":"12a","ate":"18a","min":0.5,"max":1.0},{"sexo":"M","de":"18a","ate":"61a","min":0.9,"max":1.3},{"sexo":"M","de":"61a","ate":"91a","min":0.8,"max":1.3},{"sexo":"M","de":"91a","min":1.0,"max":1.7},{"sexo":"F","de":"0d","ate":"5d","min":0.3,"max":1.0},{"sexo":"F","de":"5d","ate":"4a","min":0.2,"max":0.4},{"sexo":"F","de":"4a","ate":"12a","min":0.3,"max":0.7},{"sexo":"F","de":"12a","ate":"18a","min":0.5,"max":1.0},{"sexo":"F","de":"18a","ate":"61a","min":0.6,"max":1.1},{"sexo":"F","de":"61a","ate":"91a","min":0.6,"max":1.2},{"sexo":"F","de":"91a","min":0.6,"max":1.3}]},{"id":"bilirrubina_direta","nome":"Bilirrubina direta","siglas":["BILI","BILIR","BD"],"nomes":["bilirrubina"],"excluir":["urina"],"campo":["direta"],"campo_excluir":["indireta"],"campo_unico_siglas":["BD"],"unidade":"mg/dL","faixas":[{"max":0.2,"max_excl":true}]},{"id":"bilirrubina_indireta","nome":"Bilirrubina indireta","siglas":["BILI","BILIR","BI"],"nomes":["bilirrubina"],"excluir":["urina"],"campo":["indireta"],"campo_unico_siglas":["BI"],"unidade":"mg/dL","faixas":[{"max":1.1,"max_excl":true}]},{"id":"bilirrubina_total","nome":"Bilirrubina total","siglas":["BILI","BILIR","BT"],"nomes":["bilirrubina"],"excluir":["urina"],"campo":["total"],"campo_unico_siglas":["BT"],"unidade":"mg/dL","faixas":[{"de":"0d","ate":"1d","min":2.0,"max":6.0},{"de":"1d","ate":"3d","min":6.0,"max":10.0},{"de":"3d","ate":"6d","min":4.0,"max":8.0},{"de":"6d","ate":"61a","min":0.3,"max":1.2},{"de":"61a","ate":"91a","min":0.2,"max":1.1},{"de":"91a","min":0.2,"max":0.9}]},{"id":"tgo","nome":"TGO (AST)","siglas":["TGO","AST"],"nomes":["tgo","aspartatoaminotransferase","transaminaseoxalacetica"],"excluir":[],"campo":[],"unidade":"U/L","faixas":[{"sexo":"M","max":35,"max_excl":true},{"sexo":"F","max":31,"max_excl":true}]},{"id":"tgp","nome":"TGP (ALT)","siglas":["TGP","ALT"],"nomes":["tgp","alaninaaminotransferase","transaminasepiruvica"],"excluir":[],"campo":[],"unidade":"U/L","faixas":[{"sexo":"M","max":45,"max_excl":true},{"sexo":"F","max":34,"max_excl":true}]},{"id":"ggt","nome":"Gama GT","siglas":["GGT"],"nomes":["gamagt","gamaglutamil"],"excluir":[],"campo":[],"unidade":"U/L","faixas":[{"sexo":"M","max":55,"max_excl":true},{"sexo":"F","max":38,"max_excl":true}]},{"id":"pcr","nome":"Proteína C reativa","siglas":["PCRP"],"nomes":["proteinacreativa"],"excluir":["chikungunya","zika","dengue","covid","sarscov","influenza","ultrassensivel"],"campo":[],"unidade":"mg/L","faixas":[{"max":5.0,"max_excl":true}]},{"id":"dhl","nome":"Desidrogenase láctica (DHL/LDH)","siglas":["LDH2","LDH","DHL"],"nomes":["desidrogenaselactica"],"excluir":["liquor","liquido","pleural","ascitico"],"campo":[],"unidade":"U/L","faixas":[{"de":"0d","ate":"4d","min":290,"max":775},{"de":"4d","ate":"10d","min":545,"max":2000},{"de":"10d","ate":"24m","min":180,"max":430},{"de":"24m","ate":"12a","min":110,"max":295},{"de":"12a","ate":"61a","min":100,"max":190},{"de":"61a","min":110,"max":210}]},{"id":"albumina","nome":"Albumina","siglas":["ALBU","ALB"],"nomes":["albumina"],"excluir":["urina","micro","24h","liquor","liquido"],"campo":[],"unidade":"g/dL","faixas":[{"de":"0d","ate":"5d","min":2.8,"max":4.4},{"de":"5d","ate":"15a","min":3.8,"max":5.4},{"de":"15a","ate":"20a","min":3.2,"max":4.5},{"de":"20a","ate":"61a","min":3.5,"max":5.2},{"de":"61a","ate":"91a","min":3.2,"max":4.6},{"de":"91a","min":2.9,"max":4.5}]},{"id":"fosfatase_alcalina","nome":"Fosfatase alcalina","siglas":["FAL","FALC","FA"],"nomes":["fosfatasealcalina"],"excluir":[],"campo":[],"unidade":"U/L","faixas":[{"sexo":"M","de":"0d","ate":"30d","min":75,"max":316},{"sexo":"M","de":"30d","ate":"1a","min":82,"max":383},{"sexo":"M","de":"1a","ate":"4a","min":104,"max":345},{"sexo":"M","de":"4a","ate":"7a","min":93,"max":309},{"sexo":"M","de":"7a","ate":"10a","min":86,"max":315},{"sexo":"M","de":"10a","ate":"13a","min":42,"max":362},{"sexo":"M","de":"13a","ate":"16a","min":74,"max":390},{"sexo":"M","de":"16a","ate":"19a","min":52,"max":171},{"sexo":"M","de":"19a","min":30,"max":120},{"sexo":"F","de":"0d","ate":"30d","min":48,"max":406},{"sexo":"F","de":"30d","ate":"1a","min":124,"max":341},{"sexo":"F","de":"1a","ate":"4a","min":108,"max":317},{"sexo":"F","de":"4a","ate":"7a","min":96,"max":297},{"sexo":"F","de":"7a","ate":"10a","min":69,"max":325},{"sexo":"F","de":"10a","ate":"13a","min":51,"max":332},{"sexo":"F","de":"13a","ate":"16a","min":50,"max":162},{"sexo":"F","de":"16a","ate":"19a","min":47,"max":119},{"sexo":"F","de":"19a","min":30,"max":120}]},{"id":"fosforo","nome":"Fósforo","siglas":["P+","P","FOS","FOSF"],"nomes":["fosforo"],"excluir":["urina","24h","24horas"],"campo":[],"unidade":"mg/dL","faixas":[{"sexo":"M","de":"0d","ate":"30d","min":3.9,"max":6.9},{"sexo":"M","de":"30d","ate":"1a","min":3.5,"max":6.6},{"sexo":"M","de":"1a","ate":"4a","min":3.1,"max":6.0},{"sexo":"M","de":"4a","ate":"7a","min":3.3,"max":5.6},{"sexo":"M","de":"7a","ate":"10a","min":3.0,"max":5.4},{"sexo":"M","de":"10a","ate":"13a","min":3.2,"max":5.7},{"sexo":"M","de":"13a","ate":"16a","min":2.9,"max":5.1},{"sexo":"M","de":"16a","ate":"19a","min":2.7,"max":4.9},{"sexo":"M","de":"19a","min":2.7,"max":4.5},{"sexo":"F","de":"0d","ate":"30d","min":4.3,"max":7.7},{"sexo":"F","de":"30d","ate":"1a","min":3.7,"max":6.5},{"sexo":"F","de":"1a","ate":"4a","min":3.4,"max":6.0},{"sexo":"F","de":"4a","ate":"7a","min":3.2,"max":5.5},{"sexo":"F","de":"7a","ate":"10a","min":3.1,"max":5.5},{"sexo":"F","de":"10a","ate":"13a","min":3.3,"max":5.3},{"sexo":"F","de":"13a","ate":"16a","min":2.8,"max":4.8},{"sexo":"F","de":"16a","ate":"19a","min":2.5,"max":4.8},{"sexo":"F","de":"19a","min":2.7,"max":4.5}]},{"id":"ferro","nome":"Ferro sérico","siglas":["FERO","FE","FERRO"],"nomes":["ferroserico"],"excluir":["capacidade","fixacao","ferritina","saturacao"],"campo":[],"unidade":"ug/dL","faixas":[{"de":"0d","ate":"28d","min":100,"max":250},{"de":"28d","ate":"7a","min":40,"max":100},{"de":"7a","ate":"18a","min":50,"max":120},{"sexo":"M","de":"18a","min":65,"max":175},{"sexo":"F","de":"18a","min":50,"max":170}]},{"id":"colesterol_total","nome":"Colesterol total","siglas":["COT","COL","CT","COLT"],"nomes":["colesteroltotal"],"excluir":["hdl","ldl","vldl"],"campo":[],"unidade":"mg/dL","faixas":[{"de":"0d","ate":"20a","max":170,"max_excl":true},{"de":"20a","max":190,"max_excl":true}]},{"id":"hdl","nome":"Colesterol HDL","siglas":["COHDL","HDL"],"nomes":["hdl"],"excluir":["ldl","vldl","naohdl"],"campo":[],"unidade":"mg/dL","faixas":[{"de":"0d","ate":"20a","min":45,"min_excl":true},{"de":"20a","min":40,"min_excl":true}]},{"id":"triglicerides","nome":"Triglicérides (com jejum)","siglas":["TRIGL","TRIG","TG","DTRIG"],"nomes":["triglicer"],"excluir":[],"campo":[],"unidade":"mg/dL","faixas":[{"de":"0d","ate":"10a","max":75,"max_excl":true},{"de":"10a","ate":"20a","max":90,"max_excl":true},{"de":"20a","max":150,"max_excl":true}]},{"id":"glicose","nome":"Glicose","siglas":["GLI","GLIC","GLICO"],"nomes":["glicose","glicemia"],"excluir":["urina","liquor","liquido","curva","tolerancia","posprandial","capilar","hemoglobinaglicada"],"campo":[],"gaso":["gli","glu","glicose"],"unidade":"mg/dL","faixas":[{"min":70,"max":99}]},{"id":"amilase","nome":"Amilase","siglas":["AMIL","AMILT"],"nomes":["amilase"],"excluir":["urina","24h","pancreatica"],"campo":[],"unidade":"U/L","faixas":[{"min":28,"max":100}]},{"id":"cpk","nome":"CPK (CK total)","siglas":["CPK","CK"],"nomes":["creatinofosfoquinase","creatinoquinase","cpk"],"excluir":["mb","massa"],"campo":[],"unidade":"U/L","faixas":[{"sexo":"M","min":35,"max":232},{"sexo":"F","min":21,"max":215}]},{"id":"calcio_total","nome":"Cálcio total","siglas":["CA+","CA","CAT"],"nomes":["calciototal"],"excluir":["ionico","ionizado","urina","24h"],"campo":[],"unidade":"mg/dL","faixas":[{"de":"0d","ate":"1a","min":8.7,"max":11.0},{"de":"1a","ate":"19a","min":9.3,"max":10.6},{"de":"19a","min":8.6,"max":10.3}]},{"id":"magnesio","nome":"Magnésio","siglas":["MG+","MG","MAG"],"nomes":["magnesio"],"excluir":["urina","24h"],"campo":[],"unidade":"mg/dL","faixas":[{"de":"0d","ate":"5m","min":1.5,"max":2.2},{"de":"5m","ate":"6a","min":1.7,"max":2.3},{"de":"6a","ate":"13a","min":1.7,"max":2.1},{"de":"13a","min":1.7,"max":2.4}]},{"id":"lipase","nome":"Lipase","siglas":["LIPA","LIP","LIPAS"],"nomes":["lipase"],"excluir":[],"campo":[],"unidade":"U/L","faixas":[{"min":13,"max":60}]},{"id":"lactato","nome":"Lactato","siglas":["LACT","LAC","ACLAT","LACTATO"],"nomes":["lactato"],"excluir":["liquor","liquido","desidrogenase"],"campo":[],"gaso":["lac","lactato"],"unidade":"mmol/L","faixas":[{"material":"venoso","min":0.5,"max":2.2},{"material":"arterial","min":0.5,"max":1.6}]},{"id":"sodio","nome":"Sódio","siglas":["NA+","NA"],"nomes":["sodio"],"excluir":["urina","24h"],"campo":[],"gaso":["na"],"unidade":"mmol/L","equivalentes":["mEq/L"],"faixas":[{"de":"0d","ate":"91a","min":136,"max":145},{"de":"91a","min":132,"max":146}]},{"id":"potassio","nome":"Potássio","siglas":["K+","K"],"nomes":["potassio"],"excluir":["urina","24h"],"campo":[],"gaso":["k"],"unidade":"mmol/L","equivalentes":["mEq/L"],"faixas":[{"min":3.5,"max":5.1}]},{"id":"hc_eritrocitos","nome":"Eritrócitos","siglas":["HC"],"so_siglas":true,"nomes":["hemacias","eritrocitos"],"campo":["hemacias","eritrocitos"],"unidade":"milhões/mm³","prioridade":"tabela","equivalentes":["tera/L","10^12/L","x10^12/L","10^6/µL","x10^6/µL","10^6/mm³","milhoes/mm³"],"faixas":[{"de":"0d","ate":"1d","min":3.9,"max":5.5},{"de":"1d","ate":"8d","min":3.9,"max":6.0},{"de":"8d","ate":"15d","min":3.6,"max":6.0},{"de":"15d","ate":"2m","min":3.0,"max":5.5},{"de":"2m","ate":"6m","min":3.1,"max":4.5},{"de":"6m","ate":"2a","min":3.7,"max":6.0},{"de":"2a","ate":"3a","min":4.1,"max":5.1},{"sexo":"M","de":"3a","ate":"6a","min":4.1,"max":5.3},{"sexo":"M","de":"6a","ate":"12a","min":4.2,"max":5.1},{"sexo":"M","de":"12a","ate":"16a","min":4.4,"max":5.5},{"sexo":"M","de":"16a","min":4.1,"max":5.6},{"sexo":"F","de":"3a","ate":"6a","min":4.1,"max":5.2},{"sexo":"F","de":"6a","ate":"12a","min":4.1,"max":5.3},{"sexo":"F","de":"12a","ate":"16a","min":4.1,"max":5.2},{"sexo":"F","de":"16a","min":3.6,"max":5.0}]},{"id":"hc_hemoglobina","nome":"Hemoglobina","siglas":["HC"],"so_siglas":true,"nomes":["hemoglobina"],"campo":["hemoglobina"],"unidade":"g/dL","prioridade":"tabela","faixas":[{"de":"0d","ate":"8d","min":13.5,"max":22.0},{"de":"8d","ate":"15d","min":12.5,"max":21.0},{"de":"15d","ate":"2m","min":10.0,"max":20.0},{"de":"2m","ate":"6m","min":10.0,"max":14.0},{"de":"6m","ate":"2a","min":10.5,"max":13.5},{"de":"2a","ate":"3a","min":11.0,"max":14.0},{"sexo":"M","de":"3a","ate":"6a","min":11.0,"max":14.5},{"sexo":"M","de":"6a","ate":"12a","min":12.0,"max":14.0},{"sexo":"M","de":"12a","ate":"16a","min":12.8,"max":16.0},{"sexo":"M","de":"16a","min":12.5,"max":17.0},{"sexo":"F","de":"3a","ate":"6a","min":11.8,"max":14.7},{"sexo":"F","de":"6a","ate":"12a","min":12.0,"max":14.5},{"sexo":"F","de":"12a","ate":"16a","min":12.2,"max":14.8},{"sexo":"F","de":"16a","min":11.5,"max":15.0}]},{"id":"hc_hematocrito","nome":"Hematócrito","siglas":["HC"],"so_siglas":true,"nomes":["hematocrito"],"campo":["hematocrito"],"unidade":"%","prioridade":"tabela","faixas":[{"de":"0d","ate":"8d","min":42,"max":60},{"de":"8d","ate":"15d","min":39,"max":60},{"de":"15d","ate":"2m","min":31,"max":55},{"de":"2m","ate":"6m","min":28,"max":42},{"de":"6m","ate":"2a","min":33,"max":40},{"de":"2a","ate":"3a","min":33,"max":42},{"sexo":"M","de":"3a","ate":"6a","min":33,"max":43},{"sexo":"M","de":"6a","ate":"12a","min":35.8,"max":42.4},{"sexo":"M","de":"12a","ate":"16a","min":37.3,"max":47.3},{"sexo":"M","de":"16a","min":37.5,"max":51.0},{"sexo":"F","de":"3a","ate":"6a","min":35,"max":44},{"sexo":"F","de":"6a","ate":"12a","min":35.7,"max":43.0},{"sexo":"F","de":"12a","ate":"16a","min":36.3,"max":43.4},{"sexo":"F","de":"16a","min":34.5,"max":45.0}]},{"id":"hc_vcm","nome":"VCM","siglas":["HC"],"so_siglas":true,"nomes":["vcm"],"campo":["vcm"],"unidade":"fL","prioridade":"tabela","equivalentes":["fl","µm³","um³","um3"],"faixas":[{"de":"0d","ate":"2d","min":101,"max":128},{"de":"2d","ate":"3d","min":101,"max":122},{"de":"3d","ate":"5d","min":95,"max":121},{"de":"5d","ate":"7d","min":95,"max":123},{"de":"7d","ate":"8d","min":96,"max":129},{"de":"8d","ate":"15d","min":90,"max":131},{"de":"15d","ate":"22d","min":90,"max":119},{"de":"22d","ate":"2m","min":85,"max":119},{"de":"2m","ate":"7m","min":74,"max":108},{"de":"7m","ate":"3a","min":70,"max":90},{"de":"3a","ate":"7a","min":75,"max":90},{"de":"7a","ate":"13a","min":77,"max":95},{"de":"13a","min":80.0,"max":99.9}]},{"id":"hc_hcm","nome":"HCM","siglas":["HC"],"so_siglas":true,"nomes":["hcm"],"campo":["hcm"],"unidade":"pg","prioridade":"tabela","campo_excluir":["chcm"],"faixas":[{"de":"0d","ate":"1m","min":27,"max":31},{"de":"1m","ate":"12m","min":25,"max":29},{"de":"12m","ate":"3a","min":25,"max":29},{"de":"3a","ate":"10a","min":26,"max":29},{"de":"10a","ate":"13a","min":26,"max":29},{"de":"13a","min":23.8,"max":33.4}]},{"id":"hc_chcm","nome":"CHCM","siglas":["HC"],"so_siglas":true,"nomes":["chcm"],"campo":["chcm"],"unidade":"g/dL","prioridade":"tabela","faixas":[{"de":"0d","ate":"7m","min":30,"max":36},{"de":"7m","ate":"13a","min":31,"max":36},{"de":"13a","min":31.4,"max":36.0}]},{"id":"hc_rdw","nome":"RDW","siglas":["HC"],"so_siglas":true,"nomes":["rdw"],"campo":["rdw"],"unidade":"%","prioridade":"tabela","faixas":[{"min":12.0,"max":15.4}]},{"id":"hc_leucocitos_totais","nome":"Leucócitos totais","siglas":["HC"],"so_siglas":true,"nomes":["leucocitostotais"],"campo":["leucocitostotais"],"unidade":"/mm³","prioridade":"tabela","equivalentes":["/µL","/uL","/mm³","/mm3","mm³","mm3"],"faixas":[{"de":"0d","ate":"4a","min":5000,"max":15000},{"de":"4a","ate":"15a","min":4500,"max":11000},{"de":"15a","min":3600,"max":12000}]},{"id":"hc_leucocitos_mil","nome":"Leucócitos (mil/mm³)","siglas":["HC"],"so_siglas":true,"nomes":["leucocitos"],"campo":["leucocitos"],"unidade":"mil/mm³","prioridade":"tabela","equivalentes":["/µL","/uL","/mm³","/mm3","mm³","mm3","10^3/µL","x10^3/µL","mil/mm3"],"campo_excluir":["totais"],"escala":"mil","faixas":[{"de":"0d","ate":"4a","min":5.0,"max":15.0},{"de":"4a","ate":"15a","min":4.5,"max":11.0},{"de":"15a","min":3.6,"max":12.0}]},{"id":"hc_bastonetes_pct","nome":"Bastonetes %","siglas":["HC"],"so_siglas":true,"nomes":["bastonete"],"campo":["bastonete"],"unidade":"%","prioridade":"tabela","campo_unidade":["%"],"faixas":[{"de":"0d","ate":"4a","min":2,"max":8},{"de":"4a","ate":"15a","min":2,"max":4},{"de":"15a","min":0,"max":5}]},{"id":"hc_bastonetes_abs","nome":"Bastonetes absoluto","siglas":["HC"],"so_siglas":true,"nomes":["bastonete"],"campo":["bastonete"],"unidade":"/mm³","prioridade":"tabela","equivalentes":["/µL","/uL","/mm³","/mm3","mm³","mm3"],"campo_unidade":["/µL","/uL","/mm³","/mm3","mm³","mm3"],"faixas":[{"de":"0d","ate":"4a","min":100,"max":1200},{"de":"4a","ate":"15a","min":90,"max":440},{"de":"15a","min":0,"max":600}]},{"id":"hc_segmentados_pct","nome":"Segmentados %","siglas":["HC"],"so_siglas":true,"nomes":["segmentado"],"campo":["segmentado"],"unidade":"%","prioridade":"tabela","campo_unidade":["%"],"faixas":[{"de":"0d","ate":"4a","min":20,"max":40},{"de":"4a","ate":"15a","min":35,"max":55},{"de":"15a","min":40,"max":75}]},{"id":"hc_segmentados_abs","nome":"Segmentados absoluto","siglas":["HC"],"so_siglas":true,"nomes":["segmentado"],"campo":["segmentado"],"unidade":"/mm³","prioridade":"tabela","equivalentes":["/µL","/uL","/mm³","/mm3","mm³","mm3"],"campo_unidade":["/µL","/uL","/mm³","/mm3","mm³","mm3"],"faixas":[{"de":"0d","ate":"4a","min":1000,"max":6000},{"de":"4a","ate":"15a","min":1575,"max":6050},{"de":"15a","min":1440,"max":9000}]},{"id":"hc_eosinofilos_pct","nome":"Eosinófilos %","siglas":["HC"],"so_siglas":true,"nomes":["eosinofilos","eosinofllos"],"campo":["eosinofilos","eosinofllos"],"unidade":"%","prioridade":"tabela","campo_unidade":["%"],"faixas":[{"de":"0d","ate":"4a","min":4,"max":10},{"de":"4a","ate":"15a","min":4,"max":8},{"de":"15a","min":1,"max":5}]},{"id":"hc_eosinofilos_abs","nome":"Eosinófilos absoluto","siglas":["HC"],"so_siglas":true,"nomes":["eosinofilos","eosinofllos"],"campo":["eosinofilos","eosinofllos"],"unidade":"/mm³","prioridade":"tabela","equivalentes":["/µL","/uL","/mm³","/mm3","mm³","mm3"],"campo_unidade":["/µL","/uL","/mm³","/mm3","mm³","mm3"],"faixas":[{"de":"0d","ate":"4a","min":200,"max":1500},{"de":"4a","ate":"15a","min":180,"max":880},{"de":"15a","min":36,"max":600}]},{"id":"hc_basofilos_pct","nome":"Basófilos %","siglas":["HC"],"so_siglas":true,"nomes":["basofilo"],"campo":["basofilo"],"unidade":"%","prioridade":"tabela","campo_unidade":["%"],"faixas":[{"de":"0d","ate":"4a","min":0,"max":1},{"de":"4a","ate":"15a","min":0,"max":1},{"de":"15a","min":0,"max":2}]},{"id":"hc_basofilos_abs","nome":"Basófilos absoluto","siglas":["HC"],"so_siglas":true,"nomes":["basofilo"],"campo":["basofilo"],"unidade":"/mm³","prioridade":"tabela","equivalentes":["/µL","/uL","/mm³","/mm3","mm³","mm3"],"campo_unidade":["/µL","/uL","/mm³","/mm3","mm³","mm3"],"faixas":[{"de":"0d","ate":"4a","min":50,"max":150},{"de":"4a","ate":"15a","min":45,"max":110},{"de":"15a","min":0,"max":240}]},{"id":"hc_linfocitos_pct","nome":"Linfócitos %","siglas":["HC"],"so_siglas":true,"nomes":["linfocito"],"campo":["linfocito"],"unidade":"%","prioridade":"tabela","campo_unidade":["%"],"campo_excluir":["atipic","reativ","prolinf"],"faixas":[{"de":"0d","ate":"4a","min":40,"max":60},{"de":"4a","ate":"15a","min":30,"max":55},{"de":"15a","min":20,"max":45}]},{"id":"hc_linfocitos_abs","nome":"Linfócitos absoluto","siglas":["HC"],"so_siglas":true,"nomes":["linfocito"],"campo":["linfocito"],"unidade":"/mm³","prioridade":"tabela","equivalentes":["/µL","/uL","/mm³","/mm3","mm³","mm3"],"campo_unidade":["/µL","/uL","/mm³","/mm3","mm³","mm3"],"campo_excluir":["atipic","reativ","prolinf"],"faixas":[{"de":"0d","ate":"4a","min":2000,"max":9000},{"de":"4a","ate":"15a","min":1350,"max":6050},{"de":"15a","min":720,"max":5400}]},{"id":"hc_monocitos_pct","nome":"Monócitos %","siglas":["HC"],"so_siglas":true,"nomes":["monocito"],"campo":["monocito"],"unidade":"%","prioridade":"tabela","campo_unidade":["%"],"faixas":[{"de":"0d","ate":"4a","min":4,"max":10},{"de":"4a","ate":"15a","min":4,"max":10},{"de":"15a","min":1,"max":12}]},{"id":"hc_monocitos_abs","nome":"Monócitos absoluto","siglas":["HC"],"so_siglas":true,"nomes":["monocito"],"campo":["monocito"],"unidade":"/mm³","prioridade":"tabela","equivalentes":["/µL","/uL","/mm³","/mm3","mm³","mm3"],"campo_unidade":["/µL","/uL","/mm³","/mm3","mm³","mm3"],"faixas":[{"de":"0d","ate":"4a","min":200,"max":1500},{"de":"4a","ate":"15a","min":180,"max":1100},{"de":"15a","min":36,"max":1440}]},{"id":"hc_plaquetas","nome":"Plaquetas","siglas":["HC"],"so_siglas":true,"nomes":["plaquetas"],"campo":["plaquetas"],"unidade":"/mm³","prioridade":"tabela","equivalentes":["/µL","/uL","/mm³","/mm3","mm³","mm3"],"escala":"abs","faixas":[{"de":"0d","ate":"6m","min":150000,"max":350000},{"de":"6m","min":150000,"max":450000}]},{"id":"hc_vpm","nome":"VPM","siglas":["HC"],"so_siglas":true,"nomes":["vpm"],"campo":["vpm"],"unidade":"fL","prioridade":"tabela","equivalentes":["fl"],"faixas":[{"sexo":"M","min":7.4,"max":11.4},{"sexo":"F","min":7.9,"max":10.8}]}]}'
# <<< REFERENCIAS_EMBUTIDAS


def _ref_candidatos():
    """Onde procurar o referencias.json, em ordem: ZION_REFERENCIAS, pasta real do zion.py, pasta do
    link/cópia, diretório atual, ~/.config/zion-cli/."""
    c = [os.environ.get("ZION_REFERENCIAS") or "", REFERENCIAS_ARQ,
         os.path.join(os.path.dirname(os.path.abspath(__file__)), "referencias.json"),
         os.path.join(os.getcwd(), "referencias.json"),
         os.path.join(os.path.expanduser("~"), ".config", "zion-cli", "referencias.json")]
    out = []
    for p in c:
        if p and p not in out:
            out.append(p)
    return out


def _ref_tabela_carregar():
    global _REF_TAB, _REF_FONTE
    if _REF_TAB is None:
        d = None
        for p in _ref_candidatos():
            if os.path.isfile(p):
                try:
                    d = json.load(open(p, encoding="utf-8")); _REF_FONTE = p
                    break
                except Exception as e:
                    sys.stderr.write(f"\n!!! ATENÇÃO: {p} inválido ({e}) — tentando o próximo\n")
        if d is None:
            d = json.loads(_REF_EMBUTIDA_JSON); _REF_FONTE = "EMBUTIDA"
            sys.stderr.write("\n" + "!" * 78 + "\n!!! ATENÇÃO: referencias.json NÃO encontrado ao lado do zion.py nem em "
                             "ZION_REFERENCIAS/cwd/~/.config/zion-cli.\n!!! Usando a cópia EMBUTIDA no zion.py. Rode o zion.py "
                             "de dentro do clone do repositório (git pull).\n" + "!" * 78 + "\n")
        tab = []
        for e in d.get("exames") or []:
            e = dict(e)
            e["_siglas"] = {str(s).upper() for s in e.get("siglas") or []}
            e["_nomes"] = [_slug(s) for s in e.get("nomes") or []]
            e["_excluir"] = [_slug(s) for s in e.get("excluir") or []]
            e["_campo"] = [_slug(s) for s in e.get("campo") or []]
            e["_campo_excl"] = [_slug(s) for s in e.get("campo_excluir") or []]
            e["_gaso"] = {_slug(s) for s in e.get("gaso") or []}
            e["_unico"] = {str(s).upper() for s in e.get("campo_unico_siglas") or []}
            e["_campo_un"] = {_unid_norm(u) for u in e.get("campo_unidade") or []}
            tab.append(e)
        if not tab:
            sys.exit("ERRO: tabela de referência vazia — a conferência não pode seguir sem ela.")
        _REF_TAB = tab
    return _REF_TAB


def _ref_fonte_txt():
    tab = _ref_tabela_carregar()
    return f"{_REF_FONTE} ({len(tab)} exames)"


def cmd_referencias(embutir=False):
    """Mostra de onde a tabela foi carregada; --embutir grava o referencias.json dentro do zion.py."""
    me = os.path.realpath(__file__)
    if embutir:
        d = json.load(open(REFERENCIAS_ARQ, encoding="utf-8"))
        emb = json.dumps(d, ensure_ascii=False, separators=(",", ":"))
        src = open(me, encoding="utf-8").read()
        i = src.index("# >>> REFERENCIAS_EMBUTIDAS\n"); j = src.index("# <<< REFERENCIAS_EMBUTIDAS")
        src = src[:i] + "# >>> REFERENCIAS_EMBUTIDAS\n_REF_EMBUTIDA_JSON = " + repr(emb) + "\n" + src[j:]
        open(me, "w", encoding="utf-8").write(src)
        print(f"Cópia embutida atualizada a partir de {REFERENCIAS_ARQ} ({len(d.get('exames') or [])} exames). "
              "Faça commit do zion.py e do referencias.json.")
        return
    print("Tabela de referência em uso: " + _ref_fonte_txt())
    if _REF_FONTE != "EMBUTIDA":
        igual = json.load(open(_REF_FONTE, encoding="utf-8")) == json.loads(_REF_EMBUTIDA_JSON)
        print("Cópia embutida no zion.py: " + ("igual ao arquivo" if igual else
              "DIFERENTE do arquivo (rode `python3 zion.py referencias --embutir`)"))
    for e in _ref_tabela_carregar():
        print(f"  {'/'.join(e.get('siglas') or [])}: {(e.get('nomes') or [''])[0]}")


def _unid_norm(u):
    u = _sem_acento(str(u or "")).lower().replace(" ", "").replace("µ", "u").replace("mcg", "ug").replace("ui/l", "u/l")
    return u.replace("meq/l", "mmol/l")   # Na/K: mEq/L = mmol/L (íons monovalentes)


def _idade_partes(nasc, coleta):
    """(dias, meses, anos) completos entre nascimento e coleta (datas locais)."""
    if not nasc or not coleta or coleta < nasc:
        return None
    dias = (coleta - nasc).days
    meses = (coleta.year - nasc.year) * 12 + coleta.month - nasc.month - (coleta.day < nasc.day)
    anos = coleta.year - nasc.year - ((coleta.month, coleta.day) < (nasc.month, nasc.day))
    return {"d": dias, "m": meses, "a": anos}


def _idade_txt(idade):
    if not idade:
        return "idade desconhecida"
    if idade["a"] >= 2:
        return f"{idade['a']} anos"
    if idade["m"] >= 1:
        return f"{idade['m']} meses"
    return f"{idade['d']} dias"


def _limite_ok(idade, lim, lado):
    if not lim:
        return True
    n, u = int(str(lim)[:-1]), str(lim)[-1]
    return idade[u] >= n if lado == "de" else idade[u] < n


def _faixa_txt(f):
    lo, hi = f.get("min"), f.get("max")
    if lo is not None and hi is not None:
        return f"{vtxt(lo)}–{vtxt(hi)}"
    if hi is not None:
        return ("< " if f.get("max_excl") else "≤ ") + vtxt(hi)
    if lo is not None:
        return ("> " if f.get("min_excl") else "≥ ") + vtxt(lo)
    return "-"


def _faixa_dentro(v, f):
    lo, hi = f.get("min"), f.get("max")
    if lo is not None and (v <= lo if f.get("min_excl") else v < lo):
        return False
    if hi is not None and (v >= hi if f.get("max_excl") else v > hi):
        return False
    return True


def _ref_paciente(vo):
    """Sexo (M/F/None), idade na coleta, material do lactato (venoso/arterial)."""
    sexo = str(vo.get("sexo") or "").upper()[:1] or None
    sexo = sexo if sexo in ("M", "F") else None
    nasc = parse_nasc(vo.get("dtNascimento"))
    col = parse_nasc(vo.get("dtColeta")) or dt.datetime.now(TZ).date()
    return sexo, _idade_partes(nasc, col)


def _lactato_material(vo):
    cd = str(vo.get("cdExame") or "").upper()
    txt = _slug(f"{(vo.get('exam') or {}).get('nmExame') or ''} {vo.get('dsMaterialExame') or ''} {vo.get('dsMaterialEspecial') or ''}")
    if cd in ("GASA",) or "arterial" in txt:
        return "arterial", "arterial"
    if cd in ("GASV",) or "venos" in txt:
        return "venoso", "venoso"
    return "arterial", "material não identificado: usado arterial (mais restrito)"


def _ref_entrada(vo, x):
    """Entrada da tabela que vale para este campo (ou None)."""
    tab = _ref_tabela_carregar()
    if not tab:
        return None
    cd = str(vo.get("cdExame") or "").upper()
    nm_ex = _slug((vo.get("exam") or {}).get("nmExame") or "")
    mat = _slug(f"{vo.get('dsMaterialExame') or ''} {vo.get('dsMaterialEspecial') or ''}")
    sl = _slug(x.get("nmExame") or "")
    if not sl or any(k in sl for k in _REF_SUB_IGNORAR):
        return None
    if cd in GASO_SIGLAS or "gasometria" in nm_ex:
        return next((e for e in tab if sl in e["_gaso"]), None)
    cands = [e for e in tab if cd in e["_siglas"]]
    if not cands:
        cands = [e for e in tab if not e.get("so_siglas") and any(k and k in nm_ex for k in e["_nomes"])]
    un_campo = _unid_norm(x.get("dsUnidadeMedida"))
    for e in cands:
        if any(k and (k in nm_ex or k in mat or k in sl) for k in e["_excluir"]):
            continue
        if e["_campo_un"] and un_campo not in e["_campo_un"]:
            continue   # ex.: hemograma — entrada do % não vale para o campo absoluto (e vice-versa)
        campo = [] if cd in e["_unico"] else e["_campo"]
        if campo:
            if (any(c in sl for c in campo) and any(k in sl for k in e["_nomes"])
                    and not any(k in sl for k in e["_campo_excl"])):
                return e
            continue
        principais = [s for s in vo.get("subExams") or []
                      if s.get("ieFormatoResultado") in ("V", "DV", "P")
                      and not any(k in _slug(s.get("nmExame") or "") for k in _REF_SUB_IGNORAR)]
        if any(k in sl for k in e["_nomes"]) or (len(principais) == 1 and principais[0] is x):
            return e
    return None


def _ref_tabela(vo, x):
    """Faixa da tabela para o campo x: None (não se aplica) ou dict com status ok/sem_faixa/unidade."""
    e = _ref_entrada(vo, x)
    if not e:
        return None
    nome = e.get("nome") or e["id"]
    un_tab = _unid_norm(e.get("unidade"))
    equiv = {un_tab} | {_unid_norm(u) for u in e.get("equivalentes") or []}
    un_tasy = _unid_norm(x.get("dsUnidadeMedida"))
    nota_un = ""
    if un_tasy in ("", "."):
        m = _UNID_RE.search(_unid_norm(x.get("dsReferencia")))
        un_tasy = _unid_norm(m.group(1)) if m else ""
        if not un_tasy:
            nota_un = f"; unidade não informada no Tasy, assumida {e.get('unidade')}"
    if un_tasy and un_tasy not in equiv:
        return {"status": "unidade", "nome": nome,
                "motivo": f"tabela {nome} ignorada: unidade do Tasy {x.get('dsUnidadeMedida') or un_tasy} ≠ {e.get('unidade')}"}
    sexo, idade = _ref_paciente(vo)
    faixas = e.get("faixas") or []
    precisa_sexo = any(f.get("sexo") for f in faixas)
    precisa_idade = any(f.get("de") or f.get("ate") for f in faixas)
    mat_txt = ""
    if any(f.get("material") for f in faixas):
        mat, mat_txt = _lactato_material(vo)
        faixas = [f for f in faixas if f.get("material") in (None, mat)]
    if precisa_sexo and not sexo:
        return {"status": "sem_faixa", "nome": nome, "motivo": f"{nome}: sexo do paciente desconhecido", "prioridade": e.get("prioridade")}
    if precisa_idade and not idade:
        return {"status": "sem_faixa", "nome": nome, "motivo": f"{nome}: idade do paciente desconhecida", "prioridade": e.get("prioridade")}
    hit = [f for f in faixas if f.get("sexo") in (None, sexo)
           and (not idade or (_limite_ok(idade, f.get("de"), "de") and _limite_ok(idade, f.get("ate"), "ate")))]
    if not hit:
        return {"status": "sem_faixa", "nome": nome, "prioridade": e.get("prioridade"),
                "motivo": f"{nome}: tabela sem faixa para {sexo or '?'} {_idade_txt(idade)}"}
    f = hit[0]
    quem = " ".join(s for s in (sexo if precisa_sexo else "", _idade_txt(idade) if precisa_idade else "", mat_txt) if s)
    return {"status": "ok", "nome": nome, "faixa": f, "unidade": e.get("unidade"), "prioridade": e.get("prioridade"),
            "escala": e.get("escala"),
            "txt": f"{_faixa_txt(f)} {e.get('unidade')} (tabela DB{', ' + quem if quem else ''}{nota_un})"}


_RE_FAIXA_TXT = re.compile(r"^\s*(\d[\d.,]*)\s*%?\s*(?:a|-|–|até)\s*(\d[\d.,]*)\s*[^\d]*$", re.I)


def _num_br(t):
    t = t.strip()
    if re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d+)?", t):
        t = t.replace(".", "")
    return float(t.replace(",", "."))


def _faixa_do_texto(ds):
    """"37% a 47%" / "12,0 a 17,5 g/dl" -> (37.0, 47.0). Só UMA faixa "A a B" com A < B; senão None."""
    m = _RE_FAIXA_TXT.match(str(ds or ""))
    if not m:
        return None
    try:
        a, b = _num_br(m.group(1)), _num_br(m.group(2))
    except ValueError:
        return None
    return (a, b) if a < b else None


def _ref_avaliar(vo):
    """Classifica cada campo com valor: dentro, fora, qualitativo alterado, sem referência ou
    divergente (Tasy × tabela do laboratório). Ver referencias.json e o comentário acima."""
    fora, alterado, sem_ref, dentro, diverg, notas, pendente = [], [], [], [], [], [], []
    for x in vo.get("subExams") or []:
        c = _campo_resultado(x)
        if not c:
            continue
        nm, sl = c
        v = sub_val(x)
        if "etfg" in sl or "filtracaoglomerular" in sl:
            # eTFG (creatinina): < 18 anos sai 0/vazio (esperado); >= 18 o Tasy calcula quando o campo Idade é preenchido
            _sx, idade = _ref_paciente(vo)
            vazio = v in (None, "") or (isinstance(v, float) and v == 0)
            if not idade:
                sem_ref.append(f"{nm}: idade do paciente desconhecida — eTFG não avaliável"); continue
            if idade["a"] < 18:
                if vazio:
                    dentro.append(f"{nm} vazio/0 (esperado: paciente < 18 anos)"); continue
            elif vazio:
                pendente.append(f"{nm} não calculado: preencha o campo Idade da creatinina (paciente ≥ 18 anos; o Tasy calcula o eTFG sozinho)")
                continue
        if v in (None, ""):
            continue
        fmt = x.get("ieFormatoResultado")
        if isinstance(v, float):
            if fmt == "P" and (x.get("prMinimo") is not None or x.get("prMaximo") is not None):
                lo, hi = _num_or_none(x.get("prMinimo")), _num_or_none(x.get("prMaximo"))
            else:
                lo, hi = _num_or_none(x.get("qtMinima")), _num_or_none(x.get("qtMaxima"))
            if lo is None and hi is None:
                # campo numérico sem qtMinima/qtMaxima: usa a faixa do próprio Tasy em prMinimo/prMaximo
                # ou no texto da referência ("37% a 47%"), se houver UMA faixa clara e na mesma escala
                lo, hi = _num_or_none(x.get("prMinimo")), _num_or_none(x.get("prMaximo"))
                if lo is None and hi is None:
                    fx = _faixa_do_texto(x.get("dsReferencia"))
                    if fx and fx[0] / 10 <= v <= fx[1] * 10:
                        lo, hi = fx
                        notas.append(f"{nm}: faixa lida do texto da referência do Tasy ({x.get('dsReferencia')})")
            faixa = f"{vtxt(lo) if lo is not None else '-'}–{vtxt(hi) if hi else '-'}"
            # faixa do Tasy vazia ou "0,00 a 0,00" (mínimo e máximo zero/ausentes) = SEM faixa -> usa a tabela
            tasy_tem = not (lo in (None, 0) and hi in (None, 0))
            tasy_dentro = None
            par = _EAS_PAR_SIMPLES.get(sl) if str(vo.get("cdExame") or "").upper() in ("URN1", "EAS") else None
            if par and not tasy_tem and any(_slug(y.get("nmExame") or "") == par and sub_val(y) is not None
                                            for y in vo.get("subExams") or []):
                # EAS: campo simples do par de sedimento (13 = 13.000/mL); quem tem a faixa é o (x1000)
                notas.append(f"{nm}: campo simples do par do sedimento — vale a faixa do campo (x1000)")
                continue
            if v == 0 and not tasy_tem and _ref_entrada(vo, x) is None:
                if any(k in sl for k in _CAMPO_AUX_ZERO):
                    # campo auxiliar zerado sem referência (ex.: "Volume Ácido Úrico" em soro) = campo vazio
                    notas.append(f"{nm} = 0 sem referência: campo auxiliar vazio (ignorado)")
                    continue
                if any(k in sl for k in _CELULAS_ZERO_NORMAL):
                    dentro.append(f"{nm} 0 (normal: célula imatura/atípica ausente)")
                    continue
                # 0 em resultado real sem referência (eosinófilos, bastonetes, plaquetas, HCO3, Hct...) NÃO é ignorado
                sem_ref.append(f"{nm} 0 (valor 0 sem referência — confira; não é ignorado)")
                continue
            if tasy_tem:
                tasy_dentro = not ((lo is not None and lo != 0 and v < lo) or (hi and v > hi))
            tab = None
            try:
                tab = _ref_tabela(vo, x)
            except Exception as e:   # tabela nunca derruba a conferência
                notas.append(f"{nm}: erro na tabela de referência ({e})")
            tab_motivo = None
            if tab and tab["status"] == "sem_faixa" and tab.get("prioridade") == "tabela":
                sem_ref.append(f"{nm} {vtxt(v)} ({tab['motivo']}" + (f"; Tasy {faixa} só informativo" if tasy_tem else "") + ")")
                continue
            if tab and tab["status"] in ("unidade", "sem_faixa"):
                notas.append(tab["motivo"])
                tab_motivo = tab["motivo"]
                tab = None
            if tab and tasy_tem:
                # regra global: Tasy e tabela com faixa -> vale a TABELA; a do Tasy fica só informativa
                tab_d = None if tab.get("escala") else _faixa_dentro(v, tab["faixa"])
                if tab_d is not None and tab_d != tasy_dentro:
                    notas.append(f"{nm}: Tasy {faixa} diria {'dentro' if tasy_dentro else 'FORA'}; vale a tabela "
                                 f"({'dentro' if tab_d else 'FORA'})")
                else:
                    notas.append(f"{nm}: faixa do Tasy {faixa} só informativa (vale a tabela do laboratório)")
                tasy_tem = False
                tab["txt"] += f"; Tasy {faixa} só informativo"
            if tab:
                vt = v
                if tab.get("escala") == "mil" and v >= 1000:      # faixa em milhares, valor absoluto
                    vt = v / 1000; notas.append(f"{nm}: {vtxt(v)} comparado como {vtxt(vt)} mil (faixa da tabela em milhares)")
                elif tab.get("escala") == "abs" and 0 < v < 2000:  # faixa absoluta, valor em milhares
                    vt = v * 1000; notas.append(f"{nm}: {vtxt(v)} comparado como {vtxt(vt)} (valor em milhares)")
                tab_dentro = _faixa_dentro(vt, tab["faixa"])
                if tasy_tem and tasy_dentro != tab_dentro:
                    diverg.append(f"{nm} {vtxt(v)}: Tasy {faixa} diz {'dentro' if tasy_dentro else 'FORA'}; "
                                  f"tabela {tab['txt']} diz {'dentro' if tab_dentro else 'FORA'}")
                elif not tab_dentro:
                    fora.append(f"{nm} {vtxt(v)} fora de {tab['txt']}" + (f" e do Tasy {faixa}" if tasy_tem else ""))
                else:
                    dentro.append(f"{nm} {vtxt(v)} (ref {tab['txt']}" + (f"; Tasy {faixa}" if tasy_tem else "") + ")")
                continue
            if not tasy_tem:
                sem_ref.append(f"{nm} {vtxt(v)} (" + (tab_motivo or "sem faixa numérica no Tasy nem na tabela") + ")")
            elif not tasy_dentro:
                fora.append(f"{nm} {vtxt(v)} fora de {faixa}")
            else:
                dentro.append(f"{nm} {vtxt(v)} (ref {faixa})")
            continue
        vs, rs = _slug(v), _slug(x.get("dsReferencia") or "")
        tipo, ref_n, ref_p = _qual_tipo(vs), bool(rs) and any(n in rs for n in _NEUTROS), bool(rs) and any(p in rs for p in _POSITIVOS)
        if tipo == "naorealizado":
            continue
        if tipo == "neutro" and not ref_p:
            dentro.append(f"{nm} {v}" + (f" (ref {x.get('dsReferencia')})" if rs else " (valor normal)"))
        elif tipo == "positivo" and ref_n:
            fora.append(f"{nm} {v} (referência: {x.get('dsReferencia')})")
        elif tipo == "positivo" and not _eh_tipagem(sl):
            alterado.append(f"{nm} {v}")
        elif rs and (vs in rs or rs in vs):
            dentro.append(f"{nm} {v} (ref {x.get('dsReferencia')})")
        else:
            sem_ref.append(f"{nm} {v}" + (f" (ref {x.get('dsReferencia')})" if rs else " (sem referência determinável)"))
    return {"fora": fora, "alterado": alterado, "sem_ref": sem_ref, "dentro": dentro,
            "divergente": diverg, "notas": notas, "pendente": pendente}


def _ref_fora(vo):
    """Campos fora da referência do próprio exame (qtMinima/qtMaxima, prMinimo/prMaximo, dsReferencia)."""
    return _ref_avaliar(vo)["fora"]


_RE_TIPAGEM_TXT = re.compile(r"\b(ab|a|b|o)\s*(\(?\s*rh\s*\)?\s*)?[:\-]?\s*(positivo|negativo|pos|neg)\b|"
                             r"\b(fator\s*)?rh\s*(\(d\))?\s*[:\-]?\s*(positivo|negativo)\b")


def _pep_sem_tipagem(t):
    """Texto do PEP em minúsculas sem acento e sem a tipagem ("TS O POSITIVO", "Rh negativo"), para que o
    POSITIVO/NEGATIVO da tipagem não seja lido como resultado de teste rápido/sorologia."""
    return _RE_TIPAGEM_TXT.sub(" ", _sem_acento(str(t)).lower())


def _pep_incoerente(pep, vo):
    """Trechos do PEP com polaridade oposta a um resultado qualitativo normal/alterado."""
    tipos = []
    for x in vo.get("subExams") or []:
        if not _campo_resultado(x):
            continue
        nmx = _slug(x.get("nmExame") or "")
        if "fatorrh" in nmx or "tiposanguineo" in nmx or "abo" in nmx:   # Rh POSITIVO/NEGATIVO não é polaridade de teste
            continue
        v = sub_val(x)
        if isinstance(v, str):
            t = _qual_tipo(_slug(v))
            if t in ("neutro", "positivo"):
                tipos.append(t)
    if not pep or not tipos or len(set(tipos)) > 1:
        return []
    tipo, avisos = tipos[0], []
    for p in pep:
        bruto = _pep_sem_tipagem(p.get("trecho") or "")
        ts = _slug(bruto)
        tem_n, tem_p = any(n in ts for n in _NEUTROS) or bool(re.search(r"\bnr\b", bruto)), any(q in ts for q in _POSITIVOS)
        if tipo == "neutro" and tem_p and not tem_n:
            avisos.append(f"PEP {p.get('dt') or ''} sugere resultado alterado: {(p.get('trecho') or '')[:120]}")
        elif tipo == "positivo" and tem_n and not tem_p:
            avisos.append(f"PEP {p.get('dt') or ''} sugere resultado normal: {(p.get('trecho') or '')[:120]}")
    return avisos


def _classificar_resultado(av, incoer, hist_ok, pep, motivo_notas=None, exige_confirmacao=False):
    """Define classe e motivo da conferência (sem I/O). av = saída de _ref_avaliar.

    exige_confirmacao=True: testes rápidos e tipagens — só COERENTE (resultado
    anterior igual) ou PEP_A_CONFIRMAR (libera só com pep_ok). Vale também para
    NÃO REAGENTE/Negativo. hemo/gaso/bioquímica: DENTRO_REFERENCIA libera direto.
    """
    if exige_confirmacao:
        if incoer:
            return "INCOERENTE", "incoerente com o histórico/PEP: " + "; ".join(incoer[:4])
        if hist_ok:
            return "COERENTE", "teste rápido/tipagem de acordo com o resultado anterior"
        return ("PEP_A_CONFIRMAR",
                "teste rápido/tipagem exige confirmação no PEP ou resultado anterior igual "
                "— leia o trecho do PEP e, se confirmar, ponha a sigla em \"pep_ok\" "
                "(a IA atesta que leu o trecho)")
    if av["fora"]:
        return "FORA_REFERENCIA", "fora da referência: " + "; ".join(av["fora"][:4])
    if av["alterado"]:
        return "QUALITATIVO_ALTERADO", "qualitativo alterado (REAGENTE/Positivo): " + "; ".join(av["alterado"][:4])
    if av.get("pendente"):
        return "CAMPO_PENDENTE", "; ".join(av["pendente"][:4])
    if av.get("divergente"):
        return ("REF_DIVERGENTE", "referência do Tasy e tabela do laboratório divergem para este valor: "
                + "; ".join(av["divergente"][:4]))
    if av["sem_ref"] or not av["dentro"]:
        detalhe = "; ".join(av["sem_ref"][:4]) or "nenhum campo com referência conhecida"
        if pep:
            return ("PEP_A_CONFIRMAR",
                    "sem referência determinável; há trecho no PEP — leia e, se bater, "
                    "ponha a sigla em \"pep_ok\" deste atendimento no arquivo"
                    + (f" ({detalhe})" if detalhe else ""))
        return "SEM_REFERENCIA", "sem referência determinável: " + detalhe
    if incoer:
        return "INCOERENTE", "incoerente com o histórico/PEP: " + "; ".join(incoer[:4])
    if hist_ok:
        return "COERENTE", "dentro da referência e de acordo com resultados anteriores"
    if pep:
        return ("DENTRO_REFERENCIA",
                "dentro da referência (sem resultado anterior; trecho no PEP é informativo e não bloqueia a liberação)")
    return ("DENTRO_REFERENCIA",
            "dentro da referência (sem resultado anterior e sem evolução no PEP; liberável)"
            + (f" ({motivo_notas})" if motivo_notas else ""))


def conferir_at(z, atend, siglas=None, dias=HIST_DIAS_PADRAO, n_notas=20):
    """Só leitura. Classifica cada exame em Digitação (30) com resultado salvo."""
    siglas = [s.upper() for s in (siglas or [])]
    data, telas = abrir_telas(z, atend, write=False)
    alvos = []
    for t in telas:
        for it in sorted(t.items, key=lambda i: i["NR_SEQ_PRESCR"]):
            cd = str(it.get("CD_EXAME") or "").upper()
            if siglas and cd not in siglas and not ("@GASO" in siglas and cd in GASO_SIGLAS):
                continue
            alvos.append((t, it))
    pf = next((str(n.get("CD_PESSOA_FISICA")) for t, it in alvos for (_g, n) in [t.nodes.get(it.get("NR_SEQ_PRESCR"), (None, {}))]
               if n.get("CD_PESSOA_FISICA")), None)
    notas, motivo_notas = (notas_clinicas(z, atend, n_notas, pf=pf) if alvos else ([], None))
    def _medica(nt):
        t_ = _sem_acento(f"{nt['tipo']} {nt['subtipo']}").upper()
        return 0 if ("MEDIC" in t_ or "UTI" in t_) else 1
    notas_ord = sorted(notas, key=lambda x: (_medica(x), -(x["dt"].timestamp() if x["dt"] else 0)))
    cache, exames = {}, []
    achadas = {(it.get("CD_EXAME") or "").upper() for _, it in alvos}
    for s in siglas:
        if s != "@GASO" and s not in achadas:
            exames.append({"sigla": s, "classe": "NAO_ENCONTRADO", "motivo": "não está na digitação deste atendimento"})
    for t, it in alvos:
        cd = str(it.get("CD_EXAME") or "").upper(); seq = it["NR_SEQ_PRESCR"]
        r = {"sigla": cd, "nome": (it.get("NM_EXAME") or "").strip(), "prescricao": t.nr, "seq": seq,
             "status": it.get("IE_STATUS_ATEND")}
        exames.append(r)
        if exame_externo_bloqueado(it):
            r.update(classe="EXTERNO", motivo="sorologia/exame externo (DB): só anexar PDF, nunca liberar pelo CLI"); continue
        if it.get("IE_STATUS_ATEND") != 30 or seq not in t.nodes:
            r.update(classe="FORA_DIGITACAO", motivo=f"status {it.get('IE_STATUS_ATEND')} (não está em Digitação)"); continue
        vo = t.build(seq)["ResultVO"]
        vals = [x for x in vo.get("subExams") or [] if sub_val(x) not in (None, 0, "")]
        if not vals:
            r.update(classe="SEM_RESULTADO", motivo="nenhum resultado salvo"); continue
        r["valores"] = "; ".join(f"{(x.get('nmExame') or '').strip()}={vtxt(sub_val(x))}" for x in vals[:8])
        av = _ref_avaliar(vo)
        r["fora_ref"] = av["fora"]
        r["ref"] = av
        hist_ok, incoer, hist_txt = False, [], []
        if any(x.get("ieFormatoResultado") in ("V", "DV", "P") for x in vo.get("subExams") or []):
            try:
                h = historico_exame(z, it, vo, atend, dias, cache, nr=t.nr)
                for c in h["campos"]:
                    if c["historico"] and c["atual"] is not None:
                        ult = c["historico"][-1]
                        hist_txt.append(f"{c['campo']}: {vtxt(c['atual'])} (último {vtxt(ult['valor'])} em {_fmt_d(ult['dt'])})")
                    incoer += [f"{c['campo']}: {x}" for x in c["avisos"] if x.startswith("mudança") or "crítica" in x]
                hist_ok = (not h["sem_historico"]) and any(c["historico"] and c["atual"] is not None for c in h["campos"])
            except Exception as e:
                r["hist_erro"] = str(e)
        try:
            ants = _hist_qual_anteriores(z, atend, cd, t.nr, dias, cache)
            q_ok, q_inc, q_txt = _hist_qual_avaliar(vo, ants)
            hist_txt += q_txt
            incoer += q_inc
            if q_inc:
                hist_ok = False
            elif q_ok:
                hist_ok = True
        except Exception as e:
            r["hist_qual_erro"] = str(e)
        r["historico"] = hist_txt[:6]; r["incoerencias"] = incoer
        g = hist_grupo(cd, r["nome"]); pep = []
        if g:
            for nt in notas_ord:
                tr, _g = trecho_relevante(nt["texto"], None, grupo=g)
                if tr:
                    pep.append({"dt": _fmt_d(nt["dt"]), "tipo": nt["subtipo"] or nt["tipo"], "trecho": tr})
                if len(pep) >= 2:
                    break
        r["pep"] = pep
        incoer += _pep_incoerente(pep, vo)
        r["incoerencias"] = incoer
        classe, motivo = _classificar_resultado(av, incoer, hist_ok, pep, motivo_notas,
                                               exige_confirmacao=exige_confirmacao_liberacao(cd, r["nome"]))
        r.update(classe=classe, motivo=motivo)
    return {"at": atend, "exames": exames, "notas_motivo": motivo_notas}


def cmd_lote_conferir_at(z, atend, siglas, dias):
    try:
        d = conferir_at(z, atend, siglas, dias)
    except SystemExit as e:
        d = {"at": atend, "erro": str(e), "exames": []}
    except Exception as e:
        d = {"at": atend, "erro": f"{type(e).__name__}: {e}", "exames": []}
    print("@@LOTE_JSON@@" + json.dumps(d, ensure_ascii=False, default=str))


def lote_conferir(z, a, path, itens):
    jobs = [(e["at"], [["_lote-conferir-at", e["at"], "--dias", a.dias] + [x for s in _siglas_lote(e) for x in ("--exame", s)]])
            for e in itens]
    preparar_sessao(z)
    print(f"LOTE etapa 3 — conferir com resultados anteriores, PEP e referência (só leitura): {len(jobs)} atendimento(s)")
    res = rodar_paralelo(jobs, a.workers, a.cli_user, imprimir=False)
    conf = {"gerado_em": time.time(), "arquivo_mtime": os.path.getmtime(path), "atendimentos": {}}
    for e in itens:
        k = e["at"]; r = res.get(k) or {}
        m = re.findall(r"^@@LOTE_JSON@@(.*)$", r.get("out", ""), re.M)
        d = json.loads(m[-1]) if m else {"at": k, "erro": _ultima_linha(r.get("err")) or "sem saída", "exames": []}
        conf["atendimentos"][str(k)] = d
        print(f"\n{'=' * 22} AT {k} — {r.get('seg', 0):.1f}s {'=' * 22}")
        if d.get("erro"):
            print(f"  FALHA: {d['erro']}"); continue
        for x in d["exames"]:
            print(f"  {x['sigla']:<8} {x['classe']:<18} {x.get('valores', '')[:70]}")
            print(f"           motivo: {x['motivo']}")
            for hline in (x.get("historico") or [])[:3]:
                print(f"           anterior: {hline}")
            for p in (x.get("pep") or []):
                print(f"           PEP {p['dt']} {p['tipo']}: {p['trecho'][:220]}")
    cp = conf_path(path)
    fd = os.open(cp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(conf, f, ensure_ascii=False, indent=1, default=str)
    cont = {}
    for d in conf["atendimentos"].values():
        for x in d.get("exames", []):
            cont[x["classe"]] = cont.get(x["classe"], 0) + 1
    falhas = [k for k, d in conf["atendimentos"].items() if d.get("erro")]
    print(f"\n## Resumo — etapa 3: conferir ({len(itens)} atendimento(s), {res.get('_total_seg', 0):.1f}s)")
    print("  " + (" | ".join(f"{k}: {v}" for k, v in sorted(cont.items())) or "nenhum exame"))
    if falhas:
        print(f"  Falhas: {', '.join(falhas)}")
    print(f"  Conferência gravada em {cp} (dados de paciente: arquivo local, permissão 600 — nunca commitar)")
    print("  Etapa 4: `lote liberar` libera COERENTE e DENTRO_REFERENCIA (hemo/gaso/bioquímica dentro da referência, mesmo sem histórico/PEP).")
    print("  PEP_A_CONFIRMAR (testes rápidos/tipagens sem resultado anterior igual, ou exame sem referência com trecho no PEP) só com \"pep_ok\".")
    print("  Não libera: FORA_REFERENCIA, CAMPO_PENDENTE, QUALITATIVO_ALTERADO, INCOERENTE, SEM_REFERENCIA, EXTERNO (salvo --externo-ok SIGLA com laudo anexado e pedido explícito), SEM_RESULTADO, FORA_DIGITACAO.")
    return conf


_CLASSES_LIBERAVEIS = frozenset({"COERENTE", "DENTRO_REFERENCIA"})


def _liberaveis(d, pep_ok, externo_ok=None):
    """COERENTE e DENTRO_REFERENCIA saem liberáveis; PEP_A_CONFIRMAR só com pep_ok;
    EXTERNO só com externo_ok (laudo anexado é conferido de novo no liberar)."""
    externo_ok = {str(s).upper().strip() for s in (externo_ok or [])}
    sim, nao = [], []
    for x in d.get("exames", []):
        if x["classe"] in _CLASSES_LIBERAVEIS or (x["classe"] == "PEP_A_CONFIRMAR" and x["sigla"] in pep_ok):
            sim.append(x)
        elif x["classe"] == "EXTERNO" and x["sigla"] in externo_ok:
            sim.append(x)
        else:
            motivo = x.get("motivo") or x["classe"]
            if x["classe"] == "PEP_A_CONFIRMAR":
                motivo = ("teste rápido/tipagem (ou exame sem referência) exige confirmação: "
                          "leia o trecho do PEP e, se confirmar, ponha a sigla em pep_ok "
                          "(a IA atesta que leu o trecho)")
            elif x["classe"] == "EXTERNO":
                motivo = ("sorologia/exame externo: só com --externo-ok SIGLA e laudo PDF anexado, "
                          "e só se o usuário pediu explicitamente")
            nao.append((x, motivo))
    return sim, nao


def lote_liberar(z, a, path, itens):
    cp = conf_path(path)
    if not os.path.exists(cp):
        sys.exit(f"Rode antes: python3 zion.py lote conferir {path}  (etapa 3; não libero sem conferência)")
    conf = json.load(open(cp))
    idade_min = (time.time() - conf.get("gerado_em", 0)) / 60
    if idade_min > LOTE_CONF_VALIDADE_MIN:
        sys.exit(f"Conferência de {idade_min:.0f} min atrás (> {LOTE_CONF_VALIDADE_MIN}). Rode `lote conferir` de novo.")
    jobs, plano, nao_lib, falhas = [], {}, [], []
    for e in itens:
        d = conf["atendimentos"].get(str(e["at"]))
        if d is None:
            falhas.append((e["at"], "-", "atendimento não estava na conferência — rode `lote conferir` de novo")); continue
        if d.get("erro"):
            falhas.append((e["at"], "-", f"conferência falhou: {d['erro']}")); continue
        ext = set(e.get("externo_ok") or []) | {str(s).upper().strip() for s in (getattr(a, "externo_ok", None) or [])}
        sim, nao = _liberaveis(d, set(e["pep_ok"]), ext)
        nao_lib += [(e["at"], x["sigla"], m) for x, m in nao]
        sim = [x for x in sim if x["sigla"] not in ("@GASO",)]
        if sim:
            plano[e["at"]] = sim
            jobs.append((e["at"], [["liberar", e["at"]] + [y for x in sim for y in ("--exame", x["sigla"])]
                                   + [y for x in sim if x["classe"] == "PEP_A_CONFIRMAR" for y in ("--pep-ok", x["sigla"])]
                                   + [y for x in sim if x["classe"] == "EXTERNO" for y in ("--externo-ok", x["sigla"])]
                                   + ["--dias", a.dias] + (["--dry-run"] if a.dry_run else [])]))
    print(f"LOTE etapa 4 — liberar UM exame por vez, só COERENTE/DENTRO_REFERENCIA (hemo/gaso/bioquímica na referência), PEP_A_CONFIRMAR com pep_ok (TR/tipagem) e EXTERNO com --externo-ok e laudo anexado (pedido explícito): "
          f"{sum(len(v) for v in plano.values())} exame(s) em {len(jobs)} atendimento(s)" + (" (dry-run: nada é enviado)" if a.dry_run else ""))
    liberados = []
    if jobs:
        preparar_sessao(z)
        res = rodar_paralelo(jobs, a.workers, a.cli_user)
        for k, _ in jobs:
            r = res.get(k) or {"out": "", "err": "não rodou", "rc": 1}
            m = re.findall(r"^Resumo: (.*)$", r["out"], re.M)
            got = {}
            for part in (m[-1].split("; ") if m else []):
                if ": " in part:
                    s, v = part.split(": ", 1); got[s.strip().upper()] = v.strip()
            for x in plano[k]:
                v = got.get(x["sigla"])
                if v and (v.startswith("liberado") or (a.dry_run and v == "dry-run")):
                    liberados.append((k, x["sigla"], v))
                elif v:
                    falhas.append((k, x["sigla"], v))
                else:
                    falhas.append((k, x["sigla"], "não processado (liberar parou antes, ou erro: " + (_ultima_linha(r["err"]) or "ver saída") + ")"))
    print("\n## Resumo único do lote")
    print(f"  {'Simulados (dry-run)' if a.dry_run else 'Liberados'}: {len(liberados)}")
    for k, s, v in liberados:
        print(f"    AT {k} {s}: {v}")
    print(f"  Digitados, NÃO liberados: {len(nao_lib)}")
    for k, s, m in nao_lib:
        print(f"    AT {k} {s}: {m}")
    print(f"  Falhas: {len(falhas)}")
    for k, s, m in falhas:
        print(f"    AT {k} {s}: {m}")
    if falhas:
        raise SystemExit(1)


def cmd_lote(z, a):
    itens = ler_lote(a.arquivo)
    if a.etapa == "digitacao":
        ok, bad = lote_digitacao(z, a, itens)
    elif a.etapa == "digitar":
        ok, bad = lote_digitar(z, a, itens)
    elif a.etapa == "conferir":
        print(f"Tabela de referência: {_ref_fonte_txt()}")
        lote_conferir(z, a, a.arquivo, itens); return
    elif a.etapa == "liberar":
        lote_liberar(z, a, a.arquivo, itens); return
    if bad:
        raise SystemExit(1)


def main():
    ap = argparse.ArgumentParser(
        prog="zion.py", formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Laboratório Zion/Tasy sem navegador. IAs: leiam AGENTS.md (regras obrigatórias) antes de usar.",
        epilog=("Ordem obrigatória, sempre para TODOS os atendimentos antes da próxima etapa:\n"
                "  1) digitacao / lote digitacao   (só colocar em Digitação)\n"
                "  2) resultado|hemo|gaso / lote digitar   (só salvar; sem histórico/PEP)\n"
                "  3) historico / lote conferir   (LER anteriores e PEP)\n"
                "  4) liberar / lote liberar   (um exame por vez; DENTRO_REFERENCIA e COERENTE DEVEM ser liberados, sem precisar de PEP)\n"
                "`liberar` confere sozinho antes de aprovar (referência/anteriores/PEP) e recusa o que não for liberável. --pep-ok só depois de LER o PEP.\n"
                "TR/tipagem/Coombs: só com resultado anterior igual ou PEP confirmado. Hemo/gaso/bioquímica: só dentro da referência (Tasy e tabela com faixa: vale a tabela). `python3 zion.py referencias` mostra a tabela em uso (rode do clone, após git pull).\n"
                "Faça só a etapa que o usuário pediu. Login derruba a outra sessão do usuário: só com autorização."))
    ap.add_argument("--user", dest="cli_user", default=None,
                    help="usuário do Zion (senão ZION_USER / arquivo salvo / prompt)")
    sp = ap.add_subparsers(dest="cmd", required=True)
    lg = sp.add_parser("login", help="valida e grava credenciais em ~/.config/zion-cli/ (prompt, env ou --password-stdin)")
    lg.add_argument("--user", dest="login_user", default=None, help="usuário do Zion")
    lg.add_argument("--password-stdin", action="store_true",
                    help="lê a senha do stdin (sem eco; nunca passe a senha no argv)")
    sp.add_parser("logout", help="apaga credenciais salvas e a sessão local")
    sp.add_parser("whoami", help="mostra só o usuário salvo (nunca a senha)")
    fl = sp.add_parser("fila", help="fila geral de pendentes por etapa, sem número de atendimento")
    fl.add_argument("--status", type=int, choices=[10, 20, 25, 26, 30], help="só esta etapa")
    fl.add_argument("--exames", action="store_true", help="lista também amostras e exames de cada atendimento")
    fl.add_argument("--resumo", action="store_true", help="só as contagens")
    fl.add_argument("--de", help="início DT_PRESCRICAO DD/MM/AAAA[ HH:MM] (padrão: há 4 dias 00:00)")
    fl.add_argument("--ate", help="fim DT_PRESCRICAO DD/MM/AAAA[ HH:MM] (padrão: hoje 23:59)")
    fl.add_argument("--json", dest="as_json", action="store_true", help="saída JSON (inclui dt_prescricao)")
    l = sp.add_parser("listar"); l.add_argument("atendimento", type=int)
    l.add_argument("--de", help="início DT_PRESCRICAO DD/MM/AAAA[ HH:MM]")
    l.add_argument("--ate", help="fim DT_PRESCRICAO DD/MM/AAAA[ HH:MM]")
    l.add_argument("--json", dest="as_json", action="store_true", help="saída JSON (inclui dt_prescricao)")
    d = sp.add_parser("digitacao", help="coloca em Digitação (status 30); aceita vários atendimentos (paralelo)")
    d.add_argument("atendimento", type=int, nargs="+"); d.add_argument("-j", "--workers", type=int, default=LOTE_WORKERS, help="atendimentos em paralelo (padrão 4)")
    d.add_argument("--dry-run", action="store_true")
    d.add_argument("--desde", type=int, choices=[10, 20, 25, 26], help="(só dry-run) simula a partir deste status")
    d.add_argument("--de", help="início DT_PRESCRICAO DD/MM/AAAA[ HH:MM]")
    d.add_argument("--ate", help="fim DT_PRESCRICAO DD/MM/AAAA[ HH:MM]")
    le = sp.add_parser("ler", help="lê o que está em Digitação; aceita vários atendimentos (paralelo)")
    le.add_argument("atendimento", type=int, nargs="+"); le.add_argument("-j", "--workers", type=int, default=LOTE_WORKERS, help="atendimentos em paralelo (padrão 4)")
    lb = sp.add_parser("liberar", help="confere AGORA (referência, anteriores, PEP) e só então aprova e libera UM exame por vez; recusa o que não for liberável")
    lb.add_argument("atendimento", type=int)
    lb.add_argument("--exame", action="append", required=True, help="SIGLA do exame; repita para vários (liberados um de cada vez)")
    lb.add_argument("--dry-run", action="store_true", help="faz a conferência e mostra a decisão, sem aprovar/liberar nada")
    lb.add_argument("--pep-ok", action="append", default=[], metavar="SIGLA",
                    help="só para PEP_A_CONFIRMAR: a IA atesta que LEU o trecho do PEP e ele confirma o resultado (repita por sigla)")
    lb.add_argument("--externo-ok", action="append", default=[], metavar="SIGLA",
                    help="só para EXTERNO, e só se o usuário pediu explicitamente: libera a sigla se estiver em Digitação (30) com laudo PDF anexado (sem anexo, recusa)")
    lb.add_argument("--dias", type=int, default=HIST_DIAS_PADRAO, help="janela do histórico na conferência (padrão 90)")
    r = sp.add_parser("resultado"); r.add_argument("atendimento", type=int)
    r.add_argument("--exame", action="append", required=True, help="SIGLA=valor ou SIGLA.campo=valor, ex.: TGO=20.7, BILI.total=0.64")
    r.add_argument("--dry-run", action="store_true"); r.add_argument("--forcar", action="store_true")
    r.add_argument("--com-historico", action="store_true", help="após salvar, compara com o histórico e o PEP")
    r.add_argument("--sem-historico", action="store_true", help="aceito por compatibilidade; o padrão já é não comparar")
    r.add_argument("--dump-payload", help="grava os payloads do save neste arquivo")
    g = sp.add_parser("gaso"); g.add_argument("atendimento", type=int)
    for _, opt, _ in GASO_FIELDS: g.add_argument("--" + opt, type=str)
    g.add_argument("--obs", type=str, help="observação da gasometria")
    g.add_argument("--dry-run", action="store_true"); g.add_argument("--forcar", action="store_true")
    g.add_argument("--com-historico", action="store_true", help="após salvar, compara com o histórico e o PEP")
    g.add_argument("--sem-historico", action="store_true", help="aceito por compatibilidade; o padrão já é não comparar")
    g.add_argument("--hgb-hct-max", action="store_true",
                   help="se o HC já estiver salvo, grava o maior HGB/HCT nos dois (só status 30, nunca liberado)")
    g.add_argument("--dump-payload", help="grava o payload do save da gasometria neste arquivo")
    hm = sp.add_parser("hemo", help="digita e salva (sem liberar) Hemograma Completo")
    hm.add_argument("atendimento", type=int)
    for o in ("rbc", "hgb", "hct", "vcm", "hcm", "chcm", "rdw", "wbc", "neu", "lym", "mon", "eos", "bas", "plt", "vpm"):
        hm.add_argument("--" + o, type=str, required=True)
    hm.add_argument("--dry-run", action="store_true"); hm.add_argument("--forcar", action="store_true")
    hm.add_argument("--com-historico", action="store_true", help="após salvar, compara com o histórico e o PEP")
    hm.add_argument("--sem-historico", action="store_true", help="aceito por compatibilidade; o padrão já é não comparar")
    hm.add_argument("--hgb-hct-max", action="store_true",
                    help="se a gasometria já estiver salva, grava o maior HGB/HCT nos dois (só status 30, nunca liberado)")
    hm.add_argument("--dump-payload", help="grava o payload do save neste arquivo")
    cf = sp.add_parser("conferir",
                       help="só leitura: audita TODOS os exames liberados (status 40) do período")
    cf.add_argument("--de", help="início DT_PRESCRICAO DD/MM/AAAA[ HH:MM] (padrão: hoje 00:00:00)")
    cf.add_argument("--ate", help="fim DT_PRESCRICAO DD/MM/AAAA[ HH:MM] (padrão: agora)")
    cf.add_argument("--at", dest="atendimento", type=int, nargs="+", help="filtra atendimento(s); vários = paralelo"); cf.add_argument("-j", "--workers", type=int, default=LOTE_WORKERS, help="atendimentos em paralelo (padrão 4)")
    cf.add_argument("--json", dest="as_json", action="store_true", help="saída JSON")
    cf.add_argument("--sem-historico", action="store_true", help="não compara com resultados anteriores do paciente")
    cf.add_argument("--dias", type=int, default=HIST_DIAS_PADRAO, help="janela do histórico (padrão 90)")
    hi = sp.add_parser("historico", help="só leitura: resultados anteriores do paciente, tendência e Δ + evolução clínica")
    hi.add_argument("atendimento", type=int, nargs="+"); hi.add_argument("-j", "--workers", type=int, default=LOTE_WORKERS, help="atendimentos em paralelo (padrão 4)")
    hi.add_argument("--exame", action="append", help="sigla do Tasy (repita): CREA, HC…; padrão: todos")
    hi.add_argument("--dias", type=int, default=HIST_DIAS_PADRAO, help="janela em dias (padrão 90)")
    hi.add_argument("--notas", type=int, default=1, help="nº de evoluções clínicas (padrão 1)")
    hi.add_argument("--json", dest="as_json", action="store_true")
    lt = sp.add_parser("lote", help="arquivo de lote: digitacao → digitar → conferir → liberar, em paralelo entre atendimentos")
    lt.add_argument("etapa", choices=["digitacao", "digitar", "conferir", "liberar"],
                    help="digitacao=coloca em Digitação; digitar=salva resultados; conferir=histórico/PEP/referência; liberar=hemo/gaso/bioq na referência e TR/tipagem confirmados")
    lt.add_argument("arquivo", help="JSON (ou YAML) com {\"atendimentos\": [...]}")
    lt.add_argument("--dry-run", action="store_true", help="não envia nada (digitacao/digitar/liberar)")
    lt.add_argument("--externo-ok", action="append", default=[], metavar="SIGLA",
                    help="só na etapa liberar, e só se o usuário pediu explicitamente: inclui exame EXTERNO desta sigla (exige laudo PDF anexado)")
    lt.add_argument("--dias", type=int, default=HIST_DIAS_PADRAO, help="janela do histórico na conferência (padrão 90)"); lt.add_argument("-j", "--workers", type=int, default=LOTE_WORKERS, help="atendimentos em paralelo (padrão 4)")
    li = sp.add_parser("_lote-conferir-at", help=argparse.SUPPRESS)
    li.add_argument("atendimento", type=int); li.add_argument("--exame", action="append")
    li.add_argument("--dias", type=int, default=HIST_DIAS_PADRAO)
    dl = sp.add_parser("db-login", help="valida e grava o acesso do portal DB Diagnósticos (E-DB), permissão 600")
    dl.add_argument("--cpf", help="CPF do usuário do portal DB (ou DB_CPF)")
    dl.add_argument("--password-stdin", action="store_true", help="lê a senha do stdin (ou DB_PASSWORD)")
    dl.add_argument("--serv-sol", help=f"serviço solicitante (padrão {EDB_SERV_SOL_PADRAO})")
    dl.add_argument("--otp", help="código de 2 fatores, se o portal pedir")
    sp.add_parser("db-logout", help="apaga acesso e sessão do portal DB")
    sp.add_parser("db-whoami", help="mostra CPF mascarado e serviço solicitante salvos")
    for nm, hp in (("db-buscar", "só leitura: pedido DB × exames do Tasy em Digitação"),
                   ("db-anexar", "baixa o laudo de CADA exame no DB e anexa no exame certo do Tasy (sem liberar)")):
        x = sp.add_parser(nm, help=hp)
        x.add_argument("atendimento", type=int)
        x.add_argument("--chave", help="busca no DB por esta chave (pedido, nome ou atendimento)")
        x.add_argument("--pedido", help="força o número do pedido DB")
        x.add_argument("--de", help="início DT_PRESCRICAO no Tasy (padrão: há 30 dias)")
        x.add_argument("--ate", help="fim DT_PRESCRICAO no Tasy")
        if nm == "db-buscar":
            x.add_argument("--json", dest="as_json", action="store_true")
        else:
            x.add_argument("--exame", action="append", help="sigla do Tasy (repita): TOXG, TOXM…; padrão: todos em 30")
            x.add_argument("--dry-run", action="store_true", help="baixa e confere os PDFs, mas não grava no Tasy")
            x.add_argument("--substituir", action="store_true", help="troca o anexo existente (Desfazer exame PDF + novo)")
            x.add_argument("--salvar-pdf", help="guarda uma cópia dos PDFs nesta pasta")
    rf = sp.add_parser("referencias", help="só leitura, sem Tasy: mostra a tabela de referência em uso e de onde veio")
    rf.add_argument("--embutir", action="store_true", help="copia o referencias.json para dentro do zion.py (fallback)")
    a = ap.parse_args()
    t0 = time.time()
    if a.cmd == "referencias":
        cmd_referencias(a.embutir)
        return

    if a.cmd == "db-login":
        cmd_db_login(a.cpf, a.password_stdin, a.serv_sol, a.otp)
        return
    if a.cmd == "db-logout":
        for p in (db_creds_path(), db_session_path()):
            if os.path.exists(p):
                os.remove(p)
        print("Acesso e sessão do portal DB removidos.")
        return
    if a.cmd == "db-whoami":
        c = _read_json(db_creds_path())
        if not c.get("cpf"):
            print("Nenhum acesso DB salvo. Rode: python3 zion.py db-login --cpf CPF --password-stdin")
            raise SystemExit(1)
        print(f"CPF {_cpf_mascarado(c.get('cpf'))} | serviço solicitante {c.get('serv_sol') or EDB_SERV_SOL_PADRAO}")
        return

    if a.cmd == "logout":
        path = creds_path()
        if os.path.exists(path) or os.path.exists(session_path()):
            delete_creds()
            print(f"Credenciais e sessão removidas ({path}).")
        else:
            print("Nenhuma credencial salva.")
        return

    if a.cmd == "whoami":
        saved = read_creds()
        env_u = (a.cli_user or os.environ.get("ZION_USER") or "").strip()
        if env_u:
            print(env_u + (" (via env/--user)" if not saved.get("username") else f" (env/--user; salvo: {saved.get('username')})"))
        elif saved.get("username"):
            print(saved["username"])
        else:
            print("Nenhum usuário salvo. Rode: python3 zion.py login")
            raise SystemExit(1)
        return

    if a.cmd == "login":
        lu = getattr(a, "login_user", None)
        if lu:
            a.cli_user = lu.strip()
        if getattr(a, "password_stdin", False):
            pw = sys.stdin.read().rstrip("\r\n")
            if not pw:
                sys.exit("Senha vazia no stdin.")
            u = (a.cli_user or os.environ.get("ZION_USER") or "").strip()
            if not u:
                sys.exit("Com --password-stdin informe --user ou ZION_USER.")
            os.environ["ZION_USER"] = u
            os.environ["ZION_PASSWORD"] = pw
            del pw
    z = Zion(cli_user=a.cli_user)
    if a.cmd == "login":
        z.login(force_prompt=True, save_creds=True)
    elif a.cmd == "fila":
        cmd_fila(z, a.status, a.exames, a.resumo, a.de, a.ate, a.as_json)
    elif a.cmd == "listar":
        cmd_listar(z, a.atendimento, a.de, a.ate, a.as_json)
    elif a.cmd in ("digitacao", "ler", "historico") and len(set(a.atendimento)) > 1:
        cmd_multi(z, a, a.cmd, a.atendimento)
    elif a.cmd == "conferir" and a.atendimento and len(set(a.atendimento)) > 1:
        cmd_multi(z, a, "conferir", a.atendimento)
    elif a.cmd == "lote":
        cmd_lote(z, a)
    elif a.cmd == "_lote-conferir-at":
        cmd_lote_conferir_at(z, a.atendimento, a.exame, a.dias)
    elif a.cmd == "digitacao":
        cmd_digitacao(z, a.atendimento[0], a.dry_run, a.desde, a.de, a.ate)
    elif a.cmd == "ler":
        cmd_ler(z, a.atendimento[0])
    elif a.cmd == "liberar":
        cmd_liberar(z, a.atendimento, a.exame, a.dry_run, pep_ok=a.pep_ok, dias=a.dias, externo_ok=a.externo_ok)
    elif a.cmd == "resultado":
        cmd_resultado(z, a.atendimento, a.exame, a.dry_run, a.forcar, a.dump_payload)
    elif a.cmd == "hemo":
        cmd_hemo(z, a.atendimento, a, a.dry_run, a.forcar, a.dump_payload)
    elif a.cmd == "conferir":
        cmd_conferir(z, a.de, a.ate, (a.atendimento or [None])[0], a.as_json, historico=not a.sem_historico, dias=a.dias)
    elif a.cmd == "historico":
        cmd_historico(z, a.atendimento[0], a.exame, a.dias, a.notas, a.as_json)
    elif a.cmd == "db-buscar":
        cmd_db_buscar(z, a.atendimento, a.chave, a.pedido, a.de, a.ate, a.as_json)
    elif a.cmd == "db-anexar":
        cmd_db_anexar(z, a.atendimento, a.exame, a.dry_run, a.substituir, a.chave, a.pedido, a.de, a.ate, a.salvar_pdf)
    else:
        cmd_gaso(z, a.atendimento, a, a.dry_run, a.forcar, a.dump_payload)
    if a.cmd in ("resultado", "hemo", "gaso") and _HIST_SALVOS and getattr(a, "com_historico", False):
        try:
            hist_pos_salvar(z, _HIST_SALVOS)
        except Exception as e:   # nunca bloqueia: o resultado já está salvo
            print(f"AVISO: comparação com o histórico não concluída ({e}) — resultado salvo normalmente")
    log(f"[{time.time() - t0:.1f}s, {z.ncalls} chamadas de serviço]")
    if os.environ.get("ZION_TIMING"):
        _timing_report()


if __name__ == "__main__":
    main()
