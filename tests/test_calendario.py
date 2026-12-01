"""Agenda do dono no Google/Apple/Outlook (pedido do Samukka Studio, 18/11/2026: "eu uso agenda do google")."""
import datetime as dt
import urllib.parse

import pytest
from conftest import proxima

import calendario as cal
import cliente as cl
import nucleo as n


@pytest.fixture(autouse=True)
def caixa(monkeypatch):
    enviados = []
    monkeypatch.setitem(cl.ENVIAR, "fn", lambda para, assunto, texto, anexo=None: enviados.append((para, assunto, texto, anexo)) or "simulado")
    monkeypatch.setitem(cl.ENVIAR, "em_segundo_plano", False)
    return enviados


def _marcar(bd, clinica, nome="Léo; Silva, Jr"):
    c = n.clinica_por_slug(bd, "aurora")
    data = proxima(1)
    h = n.horarios_livres(bd, c, clinica["consulta"], clinica["ana"], data, data)[0]
    return n.agendar(bd, c, clinica["consulta"], clinica["ana"], data, h["hora"], nome, "54999990000", "", "web", True)


def _desdobrar(texto):
    return texto.replace("\r\n ", "")


def test_sem_email_da_agenda_configurado_nenhum_convite_sai(bd, clinica, caixa):
    _marcar(bd, clinica)
    assert caixa == []


def test_agendar_manda_convite_request_com_horario_em_utc_e_campos_escapados(bd, clinica, caixa):
    cal.configurar(bd, n.clinica_por_slug(bd, "aurora"), "Dono@Gmail.com")
    ag = _marcar(bd, clinica)
    para, assunto, _, (nome, ics, tipo) = caixa[-1]
    assert para == "dono@gmail.com" and nome == "convite.ics" and tipo.startswith("text/calendar; method=REQUEST")
    texto = _desdobrar(ics)
    hh, mm = ag["hora"].split(":")
    assert "METHOD:REQUEST" in texto and f"UID:{ag['codigo']}@agenda-clinica" in texto
    # São Paulo é UTC-3 (sem horário de verão desde 2019): 09:00 local vira 12:00Z.
    assert f"DTSTART:{ag['data'].replace('-', '')}T{int(hh) + 3:02d}{mm}00Z" in texto
    assert "Léo\\; Silva\\, Jr" in texto and "ATTENDEE;PARTSTAT=ACCEPTED;RSVP=FALSE:mailto:dono@gmail.com" in texto
    assert "Agendado" in assunto


def test_linhas_do_convite_nunca_passam_de_75_bytes_nem_partem_acento(bd, clinica, caixa):
    cal.configurar(bd, n.clinica_por_slug(bd, "aurora"), "dono@gmail.com")
    _marcar(bd, clinica, nome="João Ávila " * 6)
    ics = caixa[-1][3][1]
    assert all(len(linha.encode()) <= 75 for linha in ics.split("\r\n"))
    assert "João Ávila" in _desdobrar(ics)


def test_remarcar_reenvia_o_mesmo_uid_com_sequence_maior_e_cancelar_manda_cancel(bd, clinica, caixa):
    c = n.clinica_por_slug(bd, "aurora")
    cal.configurar(bd, c, "dono@gmail.com")
    ag = _marcar(bd, clinica)
    seq = lambda ics: int(_desdobrar(ics).split("SEQUENCE:")[1].split("\r\n")[0])  # noqa: E731
    s1 = seq(caixa[-1][3][1])
    h2 = n.horarios_livres(bd, c, clinica["consulta"], clinica["ana"], ag["data"], ag["data"])[-1]["hora"]
    n.remarcar(bd, c, n.agendamento_da_clinica(bd, c, ag["id"]), ag["data"], h2, None, "clinica")
    s2 = seq(caixa[-1][3][1])
    n.cancelar(bd, n.agendamento_da_clinica(bd, c, ag["id"]), "paciente")
    ultimo = _desdobrar(caixa[-1][3][1])
    assert s1 < s2 < seq(ultimo)
    assert "METHOD:CANCEL" in ultimo and "STATUS:CANCELLED" in ultimo and f"UID:{ag['codigo']}@agenda-clinica" in ultimo
    assert caixa[-1][3][2].startswith("text/calendar; method=CANCEL")


def test_falha_no_aviso_nao_desfaz_o_agendamento(bd, clinica, monkeypatch):
    cal.configurar(bd, n.clinica_por_slug(bd, "aurora"), "dono@gmail.com")
    monkeypatch.setitem(cl.ENVIAR, "fn", lambda *a: 1 / 0)
    monkeypatch.setattr(cl, "enviar", lambda *a, **k: 1 / 0)
    ag = _marcar(bd, clinica)
    assert bd.um("select status from agendamentos where id=?", (ag["id"],))[0] == "confirmado"


def test_link_de_assinatura_so_abre_com_o_token_e_um_novo_derruba_o_antigo(bd, clinica):
    c = n.clinica_por_slug(bd, "aurora")
    ag = _marcar(bd, clinica)
    with pytest.raises(n.Erro):  # nunca gerado: nem token vazio passa
        cal.feed(bd, c, "")
    link = cal.configurar(bd, c, novo_link=True, base="https://agenda.test")["link"]
    tok = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)["t"][0]
    assert link.startswith("https://agenda.test/c/aurora/agenda.ics?t=")
    c = n.clinica_por_slug(bd, "aurora")
    assert tok not in str(dict(c)), "o banco guarda só o hash do token"
    assert f"UID:{ag['codigo']}@agenda-clinica" in cal.feed(bd, c, tok)
    with pytest.raises(n.Erro) as e:
        cal.feed(bd, c, tok + "x")
    assert e.value.status == 404
    cal.configurar(bd, c, novo_link=True)
    with pytest.raises(n.Erro):
        cal.feed(bd, n.clinica_por_slug(bd, "aurora"), tok)


def test_email_da_agenda_invalido_e_recusado(bd, clinica):
    with pytest.raises(n.Erro) as e:
        cal.configurar(bd, n.clinica_por_slug(bd, "aurora"), "sem-arroba")
    assert e.value.codigo == "email_invalido"


def test_exportar_clinica_nao_leva_email_nem_token_da_agenda(bd, clinica):
    import migracao as mig
    c = n.clinica_por_slug(bd, "aurora")
    cal.configurar(bd, c, "dono@gmail.com", novo_link=True)
    out = str(mig.exportar(bd, n.clinica_por_slug(bd, "aurora")))
    assert "dono@gmail.com" not in out and "agenda_token" not in out


# ------------------------------------------------------------------ o caminho de volta: a agenda do Google ocupa horário no site

GOOGLE = "https://calendar.google.com/calendar/ical/dono%40gmail.com/private-abc123/basic.ics"


def _ics(*eventos):
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n" + "".join(f"BEGIN:VEVENT\r\n{e}\r\nEND:VEVENT\r\n" for e in eventos) + "END:VCALENDAR\r\n"


@pytest.fixture
def google(monkeypatch):
    cal.CACHE.clear()
    feed = {"txt": _ics()}
    monkeypatch.setitem(cal.BAIXAR, "fn", lambda url: feed["txt"])
    yield feed
    cal.CACHE.clear()


def test_compromisso_marcado_a_mao_no_google_some_dos_horarios_livres(bd, clinica, google):
    c = n.clinica_por_slug(bd, "aurora")
    data = proxima(1)
    antes = [h["hora"] for h in n.horarios_livres(bd, c, clinica["retorno"], clinica["ana"], data, data)]
    assert "10:00" in antes and "10:30" in antes
    # 13:00Z = 10:00 em São Paulo: o João do WhatsApp, das 10:00 às 10:30.
    google["txt"] = _ics(f"UID:x1@google.com\r\nDTSTART:{data.replace('-', '')}T130000Z\r\nDTEND:{data.replace('-', '')}T133000Z\r\nSUMMARY:Joao")
    assert cal.configurar_ocupado(bd, c, clinica["ana"], GOOGLE) == 1
    depois = [h["hora"] for h in n.horarios_livres(bd, c, clinica["retorno"], clinica["ana"], data, data)]
    assert "10:00" not in depois and "10:30" in depois and "09:30" in depois
    with pytest.raises(n.Erro) as e:  # e agendar por cima também é recusado
        n.agendar(bd, c, clinica["retorno"], clinica["ana"], data, "10:00", "Maria", "54999990000", "", "web", True)
    assert e.value.codigo == "horario_indisponivel"
    assert "Bia" not in str(cal.CACHE) and clinica["bia"] not in cal.CACHE, "a agenda da Ana não ocupa a Bia"


def test_evento_que_veio_do_proprio_site_nao_ocupa_duas_vezes_e_livre_ou_cancelado_nao_ocupa(bd, clinica, google):
    d = proxima(1).replace("-", "")
    txt = _ics(f"UID:abc@agenda-clinica\r\nDTSTART:{d}T130000Z\r\nDTEND:{d}T140000Z",
               f"UID:y@google.com\r\nSTATUS:CANCELLED\r\nDTSTART:{d}T130000Z\r\nDTEND:{d}T140000Z",
               f"UID:z@google.com\r\nTRANSP:TRANSPARENT\r\nDTSTART;VALUE=DATE:{d}\r\nDTEND;VALUE=DATE:{d}")
    assert cal.ocupacoes_ics(txt, "America/Sao_Paulo", dt.date(2020, 1, 1), dt.date(2030, 1, 1)) == {}


def test_tzid_dia_inteiro_e_repeticao_semanal_com_excecao(google):
    txt = _ics("UID:a\r\nDTSTART;TZID=America/Sao_Paulo:20261118T110000\r\nDTEND;TZID=America/Sao_Paulo:20261118T113000",
               "UID:b\r\nDTSTART;VALUE=DATE:20261120\r\nDTEND;VALUE=DATE:20261121",
               "UID:c\r\nDTSTART:20261116T170000Z\r\nDTEND:20261116T180000Z\r\nRRULE:FREQ=WEEKLY;BYDAY=MO,WE;COUNT=4\r\nEXDATE:20261123T170000Z",
               "UID:c\r\nRECURRENCE-ID:20261118T170000Z\r\nDTSTART:20261118T190000Z\r\nDTEND:20261118T200000Z")
    o = cal.ocupacoes_ics(txt, "America/Sao_Paulo", dt.date(2026, 11, 15), dt.date(2026, 12, 1))
    assert o["2026-11-18"] == [(660, 690), (960, 1020)]  # 11:00 local; a ocorrência das 14h foi movida para as 16h
    assert o["2026-11-20"] == [(0, 1440)]
    assert o["2026-11-16"] == [(840, 900)] and "2026-11-23" not in o and o["2026-11-25"] == [(840, 900)]
    assert "2026-11-30" not in o, "COUNT=4 conta a exceção e a movida: 16, 18, 23 e 25"


def test_compromisso_que_atravessa_a_meia_noite_ocupa_os_dois_dias(google):
    txt = _ics("UID:a\r\nDTSTART;TZID=America/Sao_Paulo:20261118T230000\r\nDTEND;TZID=America/Sao_Paulo:20261119T010000")
    o = cal.ocupacoes_ics(txt, "America/Sao_Paulo", dt.date(2026, 11, 15), dt.date(2026, 12, 1))
    assert o == {"2026-11-18": [(1380, 1440)], "2026-11-19": [(0, 60)]}


@pytest.mark.parametrize("url", ["http://calendar.google.com/calendar/ical/x/basic.ics", "https://169.254.169.254/latest/meta-data/x",
                                 "https://calendar.google.com.evil.test/calendar/ical/x/basic.ics", "file:///etc/passwd"])
def test_endereco_fora_dos_hosts_de_agenda_e_recusado_sem_buscar(bd, clinica, google, monkeypatch, url):
    buscou = []
    monkeypatch.setitem(cal.BAIXAR, "fn", lambda u: buscou.append(u) or _ics())
    with pytest.raises(n.Erro) as e:
        cal.configurar_ocupado(bd, n.clinica_por_slug(bd, "aurora"), clinica["ana"], url)
    assert e.value.codigo == "agenda_invalida" and buscou == []


def test_endereco_que_nao_le_volta_erro_e_rede_caida_mantem_a_ultima_leitura(bd, clinica, google, monkeypatch):
    c = n.clinica_por_slug(bd, "aurora")
    d = proxima(1)
    google["txt"] = "<html>login</html>"
    with pytest.raises(n.Erro) as e:
        cal.configurar_ocupado(bd, c, clinica["ana"], GOOGLE)
    assert e.value.codigo == "agenda_ilegivel"
    google["txt"] = _ics(f"UID:a\r\nDTSTART:{d.replace('-', '')}T130000Z\r\nDTEND:{d.replace('-', '')}T133000Z")
    cal.configurar_ocupado(bd, c, clinica["ana"], GOOGLE)
    monkeypatch.setitem(cal.BAIXAR, "fn", lambda url: (_ for _ in ()).throw(OSError("rede")))
    assert cal.atualizar(bd) == 0
    assert cal.ocupados(clinica["ana"], d) == [(600, 630)]


def test_endereco_secreto_nunca_volta_na_tela_do_painel_nem_no_publico(bd, clinica, google):
    import paginas as pg
    c = n.clinica_por_slug(bd, "aurora")
    cal.configurar_ocupado(bd, c, clinica["ana"], GOOGLE)
    info = n.info_publica(bd, c)
    html = pg.equipe(c, "tok", info, externas={clinica["ana"]: {"ligada": True, "estado": cal.estado(clinica["ana"])}})
    assert "private-abc123" not in html and "private-abc123" not in str(info) and "Ligada" in html
