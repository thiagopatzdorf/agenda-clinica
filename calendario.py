"""A agenda do dono no calendário que ele já usa (Google, Apple, Outlook), sem pedir senha nem permissão de conta.

Nasceu do Samukka Studio (18/11/2026): "eu uso agenda do google". Dois caminhos, porque um só não basta:
- convite por e-mail (iCalendar, RFC 5545/5546) a cada agendamento, remarcação e cancelamento. O Gmail lê o convite e põe na Agenda
  em segundos; o mesmo UID com SEQUENCE maior move o evento, e METHOD:CANCEL o tira.
- link de assinatura (`/c/<slug>/agenda.ics?t=`), que o Google relê sozinho a cada poucas horas: refaz o que um e-mail perdido não trouxe.
O link leva nome e telefone de cliente, então é segredo do dono: guardamos só o hash, e gerar outro derruba o anterior.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.request
from zoneinfo import ZoneInfo

import nucleo as n

JANELA_DIAS = (60, 365)  # o link traz de 60 dias atrás a 1 ano à frente: o calendário não precisa do histórico inteiro


def _h(tok: str) -> str:
    return hashlib.sha256(tok.encode()).hexdigest()


def configurar(bd: n.Banco, c: sqlite3.Row, email: str | None = None, novo_link: bool = False, base: str = "") -> dict:
    """E-mail que recebe os convites ("" desliga) e, com `novo_link`, um link de assinatura novo (o antigo para de valer)."""
    saida: dict = {}
    with bd.escrita() as con:
        if email is not None:
            email = str(email).strip().lower()[:120]
            if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                raise n.Erro(422, "email_invalido", "e-mail da agenda inválido")
            con.execute("update clinicas set agenda_email=? where id=?", (email, c["id"]))
            saida["email"] = email
        if novo_link:
            tok = secrets.token_urlsafe(32)
            con.execute("update clinicas set agenda_token=? where id=?", (_h(tok), c["id"]))
            saida["link"] = f"{base.rstrip('/')}/c/{c['slug']}/agenda.ics?t={tok}"
    return saida


def _esc(s: object) -> str:
    return str(s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r", "").replace("\n", "\\n")


def _dobrar(linha: str) -> str:
    """RFC 5545 §3.1: linha de no máximo 75 octetos; a continuação começa com um espaço."""
    b, partes = linha.encode(), []
    while len(b) > 75:
        corte = 75
        while (b[corte] & 0xC0) == 0x80:  # não parte um caractere UTF-8 ao meio
            corte -= 1
        partes.append(b[:corte].decode())
        b = b" " + b[corte:]
    return "\r\n".join(partes + [b.decode()])


def _quando(t: dt.datetime) -> str:
    return t.strftime("%Y%m%dT%H%M%SZ")


def _evento(bd: n.Banco, c: sqlite3.Row, r: sqlite3.Row, para: str = "") -> list[str]:
    d = n._ag_dict(bd, r)
    ini = n._inicio_utc(c["tz"], dt.date.fromisoformat(r["data"]), r["inicio"])
    seq = bd.um("select count(*) from eventos where agendamento_id=?", (r["id"],))[0]  # cada mudança soma 1: o calendário troca a versão velha
    valor = f"Valor: R$ {r['valor_centavos'] / 100:.2f}".replace(".", ",") + (f" ({r['pagamento']})" if r["pagamento"] else "") if r["valor_centavos"] else ""
    desc = "\n".join(x for x in (f"Cliente: {d['paciente_nome']}", f"Telefone: {d['paciente_telefone']}",
                                  f"E-mail: {d['paciente_email']}" if d["paciente_email"] else "", f"Profissional: {d['profissional']}", valor) if x)
    linhas = ["BEGIN:VEVENT", f"UID:{r['codigo']}@agenda-clinica", f"SEQUENCE:{seq}", f"DTSTAMP:{_quando(dt.datetime.now(dt.timezone.utc))}",
              f"DTSTART:{_quando(ini)}", f"DTEND:{_quando(ini + dt.timedelta(minutes=r['fim'] - r['inicio']))}",
              f"SUMMARY:{_esc(d['servico'] + ' · ' + d['paciente_nome'])}", f"DESCRIPTION:{_esc(desc)}",
              f"LOCATION:{_esc(', '.join(x for x in (d['local'], d['endereco']) if x))}",
              "STATUS:" + ("CANCELLED" if r["status"] == "cancelado" else "CONFIRMED")]
    if para:  # convite: o Gmail só trata como convite com organizador e convidado
        rem = re.search(r"<([^>]+)>", os.environ.get("EMAIL_REMETENTE", "")) or None
        linhas += [f"ORGANIZER;CN={_esc(c['nome'])}:mailto:{rem[1] if rem else 'agenda@genesisinnovation.io'}",
                   f"ATTENDEE;PARTSTAT=ACCEPTED;RSVP=FALSE:mailto:{para}"]
    return linhas + ["END:VEVENT"]


def ics(bd: n.Banco, c: sqlite3.Row, linhas_ag: list[sqlite3.Row], metodo: str = "PUBLISH", para: str = "") -> str:
    corpo = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Genesis//agenda-clinica//PT-BR", "CALSCALE:GREGORIAN", f"METHOD:{metodo}",
             f"X-WR-CALNAME:{_esc(c['nome'])}"]
    for r in linhas_ag:
        corpo += _evento(bd, c, r, para)
    return "\r\n".join(_dobrar(x) for x in corpo + ["END:VCALENDAR"]) + "\r\n"


def feed(bd: n.Banco, c: sqlite3.Row, tok: str) -> str:
    """O link de assinatura. Token errado ou link nunca gerado = 404, igual a página que não existe."""
    guardado = c["agenda_token"] or ""
    if not guardado or not hmac.compare_digest(guardado, _h(str(tok or ""))):
        raise n.Erro(404, "nao_encontrado", "página não encontrada")
    hoje = n.agora_local(c["tz"])[0]
    rows = bd.ler("select * from agendamentos where clinica_id=? and data between ? and ? order by data, inicio",
                  (c["id"], (hoje - dt.timedelta(days=JANELA_DIAS[0])).isoformat(), (hoje + dt.timedelta(days=JANELA_DIAS[1])).isoformat()))
    return ics(bd, c, rows)


def avisar(bd: n.Banco, ag_id: int) -> None:
    """Convite ao e-mail da agenda depois de agendar, remarcar ou cancelar. Falhar aqui nunca desfaz o agendamento."""
    import cliente as cl  # tardio: cliente importa nucleo, que chama esta função
    try:
        r = bd.um("select * from agendamentos where id=?", (ag_id,))
        c = bd.um("select * from clinicas where id=?", (r["clinica_id"],))
        para = c["agenda_email"] or ""
        if not para:
            return
        cancelado = r["status"] == "cancelado"
        metodo = "CANCEL" if cancelado else "REQUEST"
        d = n._ag_dict(bd, r)
        quando = f"{d['data'][8:10]}/{d['data'][5:7]} às {d['hora']}"
        assunto = f"{'Cancelado' if cancelado else 'Agendado'}: {d['servico']} · {d['paciente_nome']} · {quando}"
        cl.enviar(bd, c["id"], para, assunto, f"{assunto}\nTelefone: {d['paciente_telefone']}\n",
                  anexo=("convite.ics", ics(bd, c, [r], metodo, para), f"text/calendar; method={metodo}; charset=UTF-8"))
    except Exception as ex:  # o e-mail é aviso; o horário já está gravado e o link de assinatura repõe o que faltar
        print(f"calendario: aviso do agendamento {ag_id} falhou: {type(ex).__name__}: {ex}", file=sys.stderr, flush=True)


# ------------------------------------------------------------------ o caminho de volta: a agenda do dono ocupa horário no site
# O que o dono marca à mão (cliente do WhatsApp, folga) vem pelo "endereço secreto em formato iCal" da agenda dele, só leitura.
# A leitura é de fundo (`atualizar`, a cada TTL_S): a transação que grava um horário nunca espera a internet.
HOSTS_ICS = re.compile(r"^https://(calendar\.google\.com|outlook\.office365\.com|outlook\.live\.com|p\d{1,3}-caldav\.icloud\.com)/[^\s]{8,600}$")
TTL_S, TETO_BYTES = 180, 5_000_000
CACHE: dict[int, tuple[float, dict[str, list[tuple[int, int]]]]] = {}  # profissional -> (lido em, {data: [(ini, fim)]})


def _baixar(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "agenda-clinica"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.read(TETO_BYTES).decode("utf-8", "replace")


BAIXAR = {"fn": _baixar}  # trocável nos testes: nenhum teste fala com o Google


def _fuso(nome: str, padrao: dt.tzinfo) -> dt.tzinfo:
    try:
        return ZoneInfo(nome)
    except (KeyError, ValueError, OSError):
        return padrao


def _instante(valor: str, params: str, fuso: dt.tzinfo) -> dt.datetime:
    """DTSTART/DTEND nas três formas do RFC 5545 (UTC com Z, TZID=, data pura de dia inteiro), no fuso da clínica."""
    tz = _fuso(re.search(r"TZID=([^;:]+)", params)[1], fuso) if "TZID=" in params else fuso
    if len(valor) == 8:
        return dt.datetime.strptime(valor, "%Y%m%d").replace(tzinfo=fuso)
    t = dt.datetime.strptime(valor[:15], "%Y%m%dT%H%M%S")
    return t.replace(tzinfo=dt.timezone.utc).astimezone(fuso) if valor.endswith("Z") else t.replace(tzinfo=tz).astimezone(fuso)


def _repeticoes(ini: dt.datetime, rrule: str, ate: dt.datetime, excluir: set[str]) -> list[dt.datetime]:
    """Expande RRULE diária e semanal (INTERVAL, BYDAY, COUNT, UNTIL), o que agenda de barbeiro e clínica usa. Mensal e anual
    ficam só na 1ª ocorrência: limite declarado no README."""
    r = dict(x.split("=", 1) for x in rrule.split(";") if "=" in x)
    if r.get("FREQ") not in ("DAILY", "WEEKLY"):
        return [ini]
    passo, conta = int(r.get("INTERVAL", "1") or 1), int(r.get("COUNT", "0") or 0)
    fim = min(ate, _instante(r["UNTIL"], "", ini.tzinfo) + dt.timedelta(seconds=1)) if "UNTIL" in r else ate
    dias = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
    byday = {dias[d[-2:]] for d in r.get("BYDAY", "").split(",") if d[-2:] in dias} or {ini.weekday()}
    saida, d, n_ok = [], ini, 0
    while d <= fim and n_ok < (conta or 10_000):
        semana = (d.date() - (ini.date() - dt.timedelta(days=ini.weekday()))).days // 7
        if r["FREQ"] == "DAILY" and (d.date() - ini.date()).days % passo == 0 or r["FREQ"] == "WEEKLY" and d.weekday() in byday and semana % passo == 0:
            n_ok += 1
            if d.strftime("%Y%m%dT%H%M%S") not in excluir:
                saida.append(d)
        d += dt.timedelta(days=1)
    return saida


def ocupacoes_ics(texto: str, tz: str, de: dt.date, ate: dt.date) -> dict[str, list[tuple[int, int]]]:
    """{data: [(início, fim) em minutos]} do que está ocupado na agenda externa, cortado por dia, entre `de` e `ate`."""
    fuso = _fuso(tz, dt.timezone(dt.timedelta(hours=-3)))
    texto = re.sub(r"\r?\n[ \t]", "", texto)
    lim_ini, lim_fim = dt.datetime.combine(de, dt.time(), fuso), dt.datetime.combine(ate + dt.timedelta(days=1), dt.time(), fuso)
    eventos, movidos = [], {}
    for bloco in re.findall(r"BEGIN:VEVENT\r?\n(.*?)END:VEVENT", texto, re.S):
        props: dict[str, list[tuple[str, str]]] = {}
        for linha in bloco.splitlines():
            m = re.match(r"([A-Z-]+)((?:;[^:]*)?):(.*)", linha)
            if m:
                props.setdefault(m[1], []).append((m[2], m[3].strip()))
        um = lambda k: props.get(k, [("", "")])[0]  # noqa: E731
        if um("UID")[1].endswith("@agenda-clinica") or um("STATUS")[1] == "CANCELLED" or um("TRANSP")[1] == "TRANSPARENT" or "DTSTART" not in props:
            continue  # o que nasceu aqui já ocupa pelo próprio agendamento; cancelado e "livre" não ocupam
        if "RECURRENCE-ID" in props:  # ocorrência movida de uma série: some da série e entra como evento solto
            movidos.setdefault(um("UID")[1], set()).add(_instante(um("RECURRENCE-ID")[1], um("RECURRENCE-ID")[0], fuso).strftime("%Y%m%dT%H%M%S"))
        eventos.append(props)
    saida: dict[str, list[tuple[int, int]]] = {}
    for props in eventos:
        um = lambda k: props.get(k, [("", "")])[0]  # noqa: E731
        ini = _instante(um("DTSTART")[1], um("DTSTART")[0], fuso)
        fim = _instante(um("DTEND")[1], um("DTEND")[0], fuso) if "DTEND" in props else ini + (dt.timedelta(days=1) if len(um("DTSTART")[1]) == 8 else dt.timedelta())
        excluir = set(movidos.get(um("UID")[1], set())) if "RECURRENCE-ID" not in props else set()
        for p, v in props.get("EXDATE", []):
            excluir |= {_instante(x, p, fuso).strftime("%Y%m%dT%H%M%S") for x in v.split(",")}
        inicios = _repeticoes(ini, um("RRULE")[1], lim_fim, excluir) if "RRULE" in props else [ini]
        for a in inicios:
            b = a + (fim - ini)
            a, b = max(a, lim_ini), min(b, lim_fim)
            while a < b:  # corta por dia: um compromisso que atravessa a meia-noite ocupa os dois dias
                meia_noite = dt.datetime.combine(a.date() + dt.timedelta(days=1), dt.time(), fuso)
                fim_dia = min(b, meia_noite)
                saida.setdefault(a.date().isoformat(), []).append((a.hour * 60 + a.minute, 1440 if fim_dia == meia_noite else fim_dia.hour * 60 + fim_dia.minute))
                a = fim_dia
    return saida


def configurar_ocupado(bd: n.Banco, c: sqlite3.Row, profissional_id: int, url: str) -> int:
    """Liga (ou desliga, com "") a agenda externa do profissional. Lê na hora: endereço errado volta como erro, não como silêncio."""
    url = re.sub(r"^webcal://", "https://", str(url or "").strip())
    p = bd.um("select * from profissionais where id=? and clinica_id=?", (int(profissional_id), c["id"]))
    if not p:
        raise n.Erro(404, "profissional_nao_encontrado", "profissional não existe nesta clínica")
    if url and not HOSTS_ICS.fullmatch(url):  # só os hosts de agenda conhecidos: o servidor não busca endereço qualquer (SSRF)
        raise n.Erro(422, "agenda_invalida", "use o endereço secreto em formato iCal da agenda do Google, Outlook ou iCloud (https)")
    with bd.escrita() as con:
        con.execute("update profissionais set agenda_ocupado_url=? where id=?", (url, p["id"]))
    CACHE.pop(p["id"], None)
    if not url:
        return 0
    if not _ler_um(c, p["id"], url):
        raise n.Erro(422, "agenda_ilegivel", "não consegui ler essa agenda; confira se copiou o endereço secreto em formato iCal")
    return sum(len(v) for v in CACHE[p["id"]][1].values())


def _ler_um(c: sqlite3.Row, prof_id: int, url: str) -> bool:
    hoje = n.agora_local(c["tz"])[0]
    try:
        texto = BAIXAR["fn"](url)
        if "BEGIN:VCALENDAR" not in texto:
            raise ValueError("não é iCalendar")
        CACHE[prof_id] = (time.time(), ocupacoes_ics(texto, c["tz"], hoje - dt.timedelta(days=1), hoje + dt.timedelta(days=n.LIMITES["horizonte_dias"] + 1)))
        return True
    except (OSError, ValueError, KeyError, TypeError) as ex:  # fica a última leitura boa: rede caída não libera horário ocupado
        print(f"calendario: agenda externa do profissional {prof_id} não leu: {type(ex).__name__}", file=sys.stderr, flush=True)
        return False


def atualizar(bd: n.Banco) -> int:
    lidos = 0
    for p in bd.ler("select p.id, p.agenda_ocupado_url, c.tz from profissionais p join clinicas c on c.id=p.clinica_id where p.ativo=1 and p.agenda_ocupado_url!=''"):
        lidos += _ler_um(p, p["id"], p["agenda_ocupado_url"])
    return lidos


def iniciar(bd: n.Banco) -> None:
    def laco():
        while True:
            atualizar(bd)
            time.sleep(TTL_S)
    threading.Thread(target=laco, daemon=True).start()


def ocupados(prof_id: int, data_iso: str) -> list[tuple[int, int]]:
    return list(CACHE.get(prof_id, (0, {}))[1].get(data_iso, []))


def estado(prof_id: int) -> str:
    lido = CACHE.get(prof_id)
    return f"lida às {time.strftime('%H:%M', time.localtime(lido[0]))}, {sum(len(v) for v in lido[1].values())} compromissos" if lido else ""
