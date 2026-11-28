"""Outbound email — operational alerts + onboarding transactional templates.

Uses stdlib smtplib run in a thread pool so the async worker is never blocked.
Two independent send paths share the same SMTP connection plumbing
(`_smtp_send`) but have separate settings/kill-switches:

  * The ORIGINAL alert path (`send_calendar_alert` / `send_human_backup_alert`)
    - fail-open, always-on whenever `SMTP_HOST` is set (SMTP_FROM_EMAIL /
      SMTP_FROM_NAME identity). Unchanged behaviour.
  * The onboarding TRANSACTIONAL path (`send_transactional_email_message`,
    contract v1 §4 endpoint 6 / §10 / §12) - gated by its OWN `EMAIL_ENABLED`
    switch (default off) even when SMTP_HOST is already configured for the
    alerts above, with its own EMAIL_FROM_ADDRESS / EMAIL_FROM_NAME identity.
    Called by the `send_transactional_email` arq task (workers/tasks.py),
    itself enqueued by `POST /internal/notifications/email`.

Both paths are fail-open: if SMTP is not configured/enabled or the send
fails, a warning is logged and processing continues normally. NEITHER path
ever raises into its caller.
"""

import asyncio
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from enum import StrEnum

import structlog

from secretaria.config import get_settings

logger = structlog.get_logger(__name__)


def _smtp_send(to_email: str, subject: str, body: str, from_addr: str, from_name: str) -> None:
    """Blocking SMTP send — called via asyncio.to_thread.

    Shared connection/auth plumbing for both send paths in this module; only
    the From address/name differ between them (each caller resolves its own).
    """
    settings = get_settings()
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{from_name} <{from_addr}>" if from_name else from_addr
    msg["To"] = to_email
    msg.set_content(body)

    with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=15) as smtp:
        if settings.SMTP_USE_TLS:
            smtp.starttls()
        if settings.SMTP_USERNAME and settings.SMTP_PASSWORD:
            smtp.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
        smtp.send_message(msg)


def _send_sync(to_email: str, subject: str, body: str) -> None:
    """Blocking SMTP send for the operational-alert path — called via asyncio.to_thread.

    NOTE: test_tasks_helpers.py asserts this exact function (by `__name__`)
    is the one passed to `asyncio.to_thread` for the alert path — keep this
    name and signature stable.
    """
    settings = get_settings()
    from_addr = settings.SMTP_FROM_EMAIL or settings.SMTP_USERNAME
    _smtp_send(to_email, subject, body, from_addr, settings.SMTP_FROM_NAME)


async def send_calendar_alert(to_email: str, clinic_name: str) -> None:
    """Email the clinic owner when Google Calendar becomes unreachable.

    No-ops silently when SMTP_HOST is not configured.
    """
    settings = get_settings()
    if not settings.SMTP_HOST:
        return

    subject = f"[SecretarIA] Agenda do Google Calendar inacessível — {clinic_name}"
    body = (
        f"Olá,\n\n"
        f"A SecretarIA detectou que não consegue acessar o Google Calendar de "
        f"'{clinic_name}'.\n\n"
        f"Isso pode ocorrer por:\n"
        f"  • Revogação do acesso pelo Google (token expirado ou desconectado)\n"
        f"  • Instabilidade temporária na API do Google Calendar\n\n"
        f"Enquanto o problema persistir, novas consultas não poderão ser agendadas "
        f"automaticamente e as conversas serão encaminhadas para a secretária humana.\n\n"
        f"Para reconectar, acesse o painel da SecretarIA e refaça a autenticação "
        f"com o Google Calendar.\n\n"
        f"— Equipe SecretarIA"
    )

    try:
        await asyncio.to_thread(_send_sync, to_email, subject, body)
        logger.info("calendar_alert_email_sent", to=to_email, clinic=clinic_name)
    except Exception as exc:
        logger.warning(
            "calendar_alert_email_failed",
            error=str(exc),
            to=to_email,
            clinic=clinic_name,
        )


async def send_human_backup_alert(to_email: str, clinic_name: str) -> None:
    """Email the clinic owner when the human_backup_24_7 addon engages
    (an inbound message arrived outside business hours and was handed off).

    No-ops silently when SMTP_HOST is not configured.
    """
    settings = get_settings()
    if not settings.SMTP_HOST:
        return

    subject = f"[SecretarIA] Mensagem fora do horário — {clinic_name}"
    body = (
        f"Olá,\n\n"
        f"Um paciente escreveu para '{clinic_name}' fora do horário de atendimento "
        f"configurado.\n\n"
        f"A conversa foi encaminhada para a secretária humana (o bot ficará em "
        f"silêncio nela) e o paciente já recebeu uma mensagem confirmando o "
        f"recebimento.\n\n"
        f"— Equipe SecretarIA"
    )

    try:
        await asyncio.to_thread(_send_sync, to_email, subject, body)
        logger.info("human_backup_alert_email_sent", to=to_email, clinic=clinic_name)
    except Exception as exc:
        logger.warning(
            "human_backup_alert_email_failed",
            error=str(exc),
            to=to_email,
            clinic=clinic_name,
        )


# What each payment alert says: (subject, what happened, what to do). No patient, no document,
# no key, no provider URL - only the problem and where to fix it.
_PAYMENT_ALERTS: dict[str, tuple[str, str, str]] = {
    "patient_cancelled_paid": (
        "Consulta cancelada com sinal pago",
        "Um paciente cancelou uma consulta cujo sinal Pix já foi pago.",
        "Abra os itens de atenção do pagamento e resolva a devolução no painel do provedor.",
    ),
}


async def send_payment_alert(to_email: str, clinic_name: str, kind: str) -> None:
    """Email the clinic about a payment-connection or payment-flow problem.

    Fail-open and silent without SMTP_HOST, like the alerts above; NEVER raises. The
    debounce lives in `services/payments/alerts.py`.
    """
    settings = get_settings()
    if not settings.SMTP_HOST:
        return
    subject_tail, what, todo = _PAYMENT_ALERTS.get(
        kind,
        (
            "Atenção no pagamento do sinal",
            "A SecretarIA detectou um problema no pagamento do sinal.",
            "Abra o painel e confira Contexto, Pagamento do sinal.",
        ),
    )
    subject = f"[SecretarIA] {subject_tail} — {clinic_name}"
    body = f"Olá,\n\n{what}\n\n{todo}\n\n— Equipe SecretarIA"
    try:
        await asyncio.to_thread(_send_sync, to_email, subject, body)
        logger.info("payment_alert_email_sent", kind=kind, clinic=clinic_name)
    except Exception as exc:
        logger.warning(
            "payment_alert_email_failed", error=str(exc), kind=kind, clinic=clinic_name
        )


async def send_paid_cancellation_alert(to_email: str, clinic_name: str) -> bool:
    """Email the clinic that a patient cancelled a consultation whose deposit was already paid
    (owner answer 13, spec 10A.4).

    Same channel as the alerts above: SMTP only, fail-open, NEVER raises. Unlike them it says
    whether the message was handed to the SMTP server: True only then, so the sweep in
    `services/payments/attention_alerts.py` releases its claim on an item that was NOT sent and
    never repeats one that was. The body carries no patient name, no amount and no document: it
    says that a paid consultation was cancelled and where the clinic decides.
    """
    settings = get_settings()
    if not settings.SMTP_HOST:
        return False
    subject = f"[SecretarIA] Consulta cancelada com sinal já pago — {clinic_name}"
    body = (
        "Olá,\n\nUm paciente cancelou uma consulta cujo sinal já estava pago.\n\n"
        'Abra o Chat, em "Pagamentos que precisam de decisão", para ver o caso e registrar a '
        "decisão da clínica.\n\n— Equipe SecretarIA"
    )
    try:
        await asyncio.to_thread(_send_sync, to_email, subject, body)
    except Exception as exc:
        logger.warning("payment_paid_cancellation_email_failed", error=str(exc), clinic=clinic_name)
        return False
    logger.info("payment_paid_cancellation_email_sent", clinic=clinic_name)
    return True


DEPOSIT_UNAVAILABLE_SUBJECT = "Sinal do Pix não funcionou: consulta marcada sem sinal"


async def send_deposit_unavailable_alert(
    to_email: str,
    clinic_name: str,
    *,
    patient_name: str | None,
    service: str | None,
    when_local: str,
    reason_text: str,
    action_text: str,
    links: list[tuple[str, str]] | None = None,
) -> bool:
    """Email the clinic (or the doctor) that a consultation was booked WITHOUT its Pix deposit
    because the charge failed for a technical reason (TASK-071, Plan 3).

    Same channel as `send_paid_cancellation_alert`: SMTP only, NEVER raises, and True only when
    the message was handed to the SMTP server. The body names the patient and the consultation
    (name, service, local time) and a fixed reason / action from `failure_reason`; it never
    carries a document, a phone number or the patient's e-mail, and none of that reaches a log.
    The daily cap (3 per recipient) is enforced by the caller, `deposit_failure_notice`.
    `links` are (label, url) lines placed right under "O que fazer" (the Asaas panel and/or the
    deposit settings in the Portal, per reason).
    """
    settings = get_settings()
    if not settings.SMTP_HOST:
        return False
    who = f"O paciente {patient_name.strip()}" if (patient_name or "").strip() else "Um paciente"
    what = (service or "").strip() or "consulta"
    link_lines = "".join(f"\n{label}: {url}" for label, url in (links or []) if url)
    body = (
        f"Olá,\n\n{who} marcou uma consulta ({what}, {when_local}) sem o sinal pago, por "
        "causa de um problema na cobrança do sinal.\n\n"
        f"Motivo: {reason_text.strip().rstrip('.')}.\n"
        f"O que fazer: {action_text.strip().rstrip('.')}.{link_lines}\n\n"
        "Para não lotar sua caixa, avisamos no máximo 3 vezes por dia.\n\n— Equipe SecretarIA"
    )
    try:
        await asyncio.to_thread(_send_sync, to_email, DEPOSIT_UNAVAILABLE_SUBJECT, body)
    except Exception as exc:
        logger.warning("deposit_unavailable_email_failed", error_type=type(exc).__name__)
        return False
    logger.info("deposit_unavailable_email_sent", clinic=clinic_name)
    return True


NO_UNIT_SUBJECT = "Um serviço está sem unidade de atendimento"


async def send_no_unit_alert(
    to_email: str,
    clinic_name: str,
    *,
    professional_name: str,
    service_name: str,
    link: str,
) -> bool:
    """Email the clinic that a doctor + service has NO unit where it can be booked, so a patient
    could not go on with it (TASK-083, spec §6.3).

    Same channel as `send_deposit_unavailable_alert`: SMTP only, NEVER raises, True only when the
    message was handed to the SMTP server. The body names the service and the doctor and links to
    where it is fixed (`link`, the doctor's page in /contexto); it never carries anything about
    the patient (name, phone, channel). The one-per-day limit is enforced by the caller,
    `no_unit_notice`.
    """
    settings = get_settings()
    if not settings.SMTP_HOST:
        return False
    who = (professional_name or "").strip()
    with_who = f" com {who}" if who else ""
    body = (
        f"Olá,\n\nUm paciente tentou agendar {service_name.strip()}{with_who}, mas esse serviço "
        "não está liberado em nenhuma unidade de atendimento aberta. Avisamos o paciente e "
        "sugerimos outra opção.\n\n"
        "O que fazer: marque, no cadastro do médico, a unidade em que o serviço é feito "
        f"(e confira se ela está ativa e com horário).\nAbrir o cadastro: {link}\n\n"
        "Para não lotar sua caixa, avisamos no máximo 1 vez por dia para cada serviço.\n\n"
        "— Equipe SecretarIA"
    )
    try:
        await asyncio.to_thread(_send_sync, to_email, NO_UNIT_SUBJECT, body)
    except Exception as exc:
        logger.warning("no_unit_email_failed", error_type=type(exc).__name__)
        return False
    logger.info("no_unit_email_sent", clinic=clinic_name)
    return True


async def send_cancellation_escalation_alert(
    to_email: str, clinic_name: str, whatsapp_link: str | None
) -> None:
    """Email the clinic when a patient could NOT be told their consultation was cancelled.

    The last resort of `workers/tasks.py::send_cancellation_notice`: every
    retry inside the notice's validity window has been spent and WhatsApp is
    still refusing the send. Somebody is going to turn up to a consultation
    that no longer exists unless a human tells them, so this failure has to
    leave the server — an ERROR line in a log nobody is watching is not
    "handled".

    Carries the `wa.me` deep link the hub already offers for the free path, so
    the doctor can write from their own phone in one tap. That link contains
    the patient's number, which is why it goes in the BODY and never into a
    log line (see the `logger.info` below — clinic name and nothing else).

    Fail-open and silent when SMTP_HOST is not configured, exactly like the
    two alerts above: this is the escalation, it cannot itself become a new
    failure to escalate.
    """
    settings = get_settings()
    if not settings.SMTP_HOST:
        return

    subject = f"[SecretarIA] Paciente NÃO avisado do cancelamento — {clinic_name}"
    link_block = (
        f"Fale com o paciente por aqui:\n{whatsapp_link}\n\n"
        if whatsapp_link
        else "Não há um número de WhatsApp registrado para este paciente.\n\n"
    )
    body = (
        f"Olá,\n\n"
        f"Uma consulta de '{clinic_name}' foi cancelada, mas a SecretarIA NÃO "
        f"conseguiu avisar o paciente pelo WhatsApp — todas as tentativas "
        f"falharam.\n\n"
        f"O paciente não sabe que a consulta foi desmarcada. Avise-o "
        f"manualmente.\n\n"
        f"{link_block}"
        f"— Equipe SecretarIA"
    )

    try:
        await asyncio.to_thread(_send_sync, to_email, subject, body)
        logger.info("cancellation_escalation_email_sent", clinic=clinic_name)
    except Exception as exc:
        logger.warning(
            "cancellation_escalation_email_failed",
            error=str(exc),
            clinic=clinic_name,
        )


_WARNING_SUBJECT = {
    "unconfirmed": "[SecretarIA] Consulta sem confirmação — {clinic_name}",
    "delivery_failed": "[SecretarIA] Lembrete não entregue — {clinic_name}",
}


async def send_confirmation_warning_alert(
    to_email: str,
    *,
    clinic_name: str,
    warn_kind: str,
    patient_label: str,
    professional_name: str,
    service_name: str,
    when_text: str,
    reminder_label: str,
    agenda_link: str | None,
) -> bool:
    """Email the clinic that a reminded patient has not confirmed (TASK-032 R4).

    Two variants, chosen by `warn_kind` (the constants of
    models/appointment_reminder.py): `unconfirmed` - the reminder went out and
    nobody answered by the deadline; `delivery_failed` - the reminder itself
    could not be delivered, so the patient may not even know. Both tell the
    clinic what it can do in the agenda: write to the patient, mark the
    appointment confirmed, or free the slot.

    No clinical detail on purpose (no requirements, insurance or anamnese):
    name, doctor, service, date/time, which reminder, a link. The name and the
    link are PII and go in the BODY only, never into a log line - the same rule
    `send_cancellation_escalation_alert` follows for its `wa.me` link.

    Returns True only when the message was handed to SMTP, so the caller can log
    an alarm without a second attempt; False when `SMTP_HOST` is empty or the
    send raised. NEVER raises: like the alerts above, it is the end of the line.
    """
    settings = get_settings()
    if not settings.SMTP_HOST:
        return False

    subject = _WARNING_SUBJECT.get(warn_kind, _WARNING_SUBJECT["unconfirmed"]).format(
        clinic_name=clinic_name
    )
    if warn_kind == "delivery_failed":
        headline = (
            f"Não foi possível entregar o {reminder_label} da consulta de {patient_label} "
            f"com {professional_name} ({service_name}) marcada para {when_text}. "
            f"O paciente pode nem ter visto o aviso."
        )
    else:
        headline = (
            f"{patient_label} ainda não confirmou a consulta com {professional_name} "
            f"({service_name}) marcada para {when_text}.\n\n"
            f"O {reminder_label} já foi enviado e não houve resposta."
        )
    link_block = f"Abrir na agenda:\n{agenda_link}\n\n" if agenda_link else ""
    body = (
        f"Olá,\n\n"
        f"{headline}\n\n"
        f"{link_block}"
        f"Na agenda você pode enviar uma mensagem ao paciente, marcar a consulta como "
        f"confirmada ou liberar o horário.\n\n"
        f"— Equipe SecretarIA"
    )

    try:
        await asyncio.to_thread(_send_sync, to_email, subject, body)
    except Exception as exc:
        logger.warning(
            "confirmation_warning_email_failed", error_type=type(exc).__name__, clinic=clinic_name
        )
        return False
    logger.info("confirmation_warning_email_sent", clinic=clinic_name, warn_kind=warn_kind)
    return True


# WHAT each gap code means, in the doctor's own words. Two fixed strings, not a
# message assembled at the call site, so the email cannot drift from the two
# values `FlowRouterResult.professional_config_gap` is allowed to carry.
_CONFIG_GAP_CAUSE: dict[str, str] = {
    "hours": "não há nenhum horário de atendimento configurado para esse profissional",
    "services": "não há nenhum serviço configurado para esse profissional",
}
_CONFIG_GAP_FIX: dict[str, str] = {
    "hours": (
        "Abra o painel da SecretarIA, vá em Configuração > Disponibilidade e defina os "
        "dias e horários de atendimento desse profissional."
    ),
    "services": (
        "Abra o painel da SecretarIA, vá em Configuração > Serviços e marque quais "
        "serviços esse profissional atende."
    ),
}


async def send_professional_config_incomplete_alert(
    to_email: str,
    clinic_name: str,
    professional_name: str,
    gap: str,
    patient_name: str | None = None,
    patient_phone: str | None = None,
) -> None:
    """Email the clinic and/or the doctor that a patient just hit an unbookable doctor.

    The gap the deterministic flow detected is STATIC (no availability window,
    or no service on this professional) — never "the agenda happens to be
    full", which is normal and fixes itself. So this is always something a
    human has to go and configure, and the body says WHICH thing rather than
    just "algo deu errado": the whole point of the alert is that today the
    clinic learns nothing at all when a patient walks into that wall.

    Named for the sender's convenience, not the recipient's: the caller
    (`workers/tasks.py::_handle_professional_config_incomplete`) sends the SAME
    body to `tenants.contact_email` and to the doctor's own address (asked of
    brain-api, never stored here), each only when known. Personalising per
    recipient would mean two templates to keep in step for no gain — the doctor
    and the clinic both need the same four facts.

    The patient's name and number are the reason this email is useful (somebody
    can call them back), and they are also PII: they go in the BODY and NEVER
    into a log line — the same rule `send_cancellation_escalation_alert`
    follows for its `wa.me` link, which is why the `logger.info` below names
    the clinic and the gap category and nothing else.

    Fail-open and silent when SMTP_HOST is not configured, exactly like the
    three alerts above. NEVER raises into its caller.
    """
    settings = get_settings()
    if not settings.SMTP_HOST:
        return

    cause = _CONFIG_GAP_CAUSE.get(gap, "a configuração desse profissional está incompleta")
    fix = _CONFIG_GAP_FIX.get(
        gap, "Abra o painel da SecretarIA e finalize a configuração desse profissional."
    )
    who = (patient_name or "").strip() or "Um paciente"
    phone = (patient_phone or "").strip()
    contact_line = f"{who} (WhatsApp {phone}) tentou agendar" if phone else f"{who} tentou agendar"

    subject = f"[SecretarIA] Paciente não conseguiu agendar com {professional_name}"
    body = (
        f"Olá,\n\n"
        f"{contact_line} com {professional_name} na '{clinic_name}', mas a SecretarIA "
        f"não conseguiu oferecer nenhum agendamento: {cause}.\n\n"
        f"O paciente recebeu uma mensagem avisando que a equipe já foi notificada.\n\n"
        f"O que fazer:\n{fix}\n\n"
        f"Enquanto isso não for ajustado, nenhum paciente conseguirá marcar com "
        f"{professional_name}.\n\n"
        f"— Equipe SecretarIA"
    )

    try:
        await asyncio.to_thread(_send_sync, to_email, subject, body)
        logger.info("professional_config_alert_email_sent", clinic=clinic_name, gap=gap)
    except Exception as exc:
        logger.warning(
            "professional_config_alert_email_failed",
            error=str(exc),
            clinic=clinic_name,
            gap=gap,
        )


# ---------------------------------------------------------------------------
# Onboarding transactional email (contract v1 §4 endpoint 6 / §10 / §12)
# ---------------------------------------------------------------------------


def _send_transactional_sync(to_email: str, subject: str, body: str) -> None:
    """Blocking SMTP send for the transactional path — called via asyncio.to_thread.

    Uses EMAIL_FROM_ADDRESS/EMAIL_FROM_NAME (falling back to the alert path's
    SMTP_FROM_EMAIL/SMTP_FROM_NAME, then SMTP_USERNAME, when unset) so a
    deployment that only ever configured the legacy alert settings still gets
    a sane From identity for transactional email.
    """
    settings = get_settings()
    from_addr = settings.EMAIL_FROM_ADDRESS or settings.SMTP_FROM_EMAIL or settings.SMTP_USERNAME
    from_name = settings.EMAIL_FROM_NAME or settings.SMTP_FROM_NAME
    _smtp_send(to_email, subject, body, from_addr, from_name)


@dataclass(frozen=True)
class EmailTemplate:
    """One pt-BR transactional template: `str.format`-style subject + body."""

    subject: str
    body: str


class _SafeDict(dict):
    """`str.format_map` companion that leaves an unknown `{placeholder}` intact
    instead of raising `KeyError`.

    The `variables` dict for a template is supplied by a SIBLING service
    (brain-api's onboarding/doctor endpoints, via `POST
    /internal/notifications/email`) — this module has no control over, and
    must never crash on, a caller that omits an expected key. A missing
    variable renders as the literal `{name}` text rather than failing the
    send outright (the module contract is "never raises into callers").
    """

    def __missing__(self, key: str) -> str:
        # TASK-083: `unit_line` is optional by nature (most bookings have no unit) and was
        # added to templates a sibling caller might also send: absent, it says nothing.
        if key == "unit_line":
            return ""
        return "{" + key + "}"


# Variables used across templates below (a caller may omit any of these —
# see `_SafeDict`): `clinic_name`, `name` (person being addressed), `link`
# (a URL — invite/portal), `ttl_minutes` (how long a one-shot credential
# lasts), `blocker_reason` (nudge templates only), `days` and `restart_url`
# (test_window_expired only), `code` (patient_access_otp only).
_TEMPLATES: dict[str, EmailTemplate] = {
    # Confirmed R6 edits: static copy, populated from committed data only; no LLM.
    "appointment_changed_professional": EmailTemplate(
        subject="Consulta alterada — {when}",
        body=(
            "Olá, {professional_name}!\n\n"
            "A consulta de {attendee_name} mudou para:\n{changes}\n\n"
            "Dados atualizados da consulta:\n"
            "Clínica: {clinic_name}\n"
            "Médico: {professional_name}\n"
            "Paciente: {attendee_name}\n"
            "Agendado por: {patient_name}\n"
            "Serviço: {service}\n"
            "Convênio: {insurance}\n"
            "Data: {date}\n"
            "Horário: {time}\n"
            "Término: {end_time}\n"
            "{unit_line}\n"
            "{agenda_line}{calendar_line}"
            "— Equipe SecretarIA"
        ),
    ),
    # Patient-facing confirmation (Portal). Carries what the patient needs to show
    # up, plus the public add-to-calendar link; `*_line` fields arrive pre-rendered
    # (empty when there is nothing to say) because EmailTemplate has no branching.
    "appointment_booked_patient": EmailTemplate(
        subject="Consulta confirmada — {when}",
        body=(
            "Olá!\n\n"
            "Sua consulta na {clinic_name} está confirmada:\n\n"
            "Serviço: {service}\n"
            "Quando: {when}\n"
            "{insurance_line}"
            "{unit_line}"
            "\n"
            "{calendar_line}"
            "{invite_line}"
            "— {clinic_name}"
        ),
    ),
    # Clinic-side record of a booking, identified without patient PII.
    #
    # Identified the way the clinic thinks about it - which doctor, which
    # service, when - plus the agenda link (`agenda_line`, DOCTOR_AGENDA_URL).
    # The appointment id used to head the list ("Agendamento: <uuid>"), which
    # nobody at a clinic can read; it survives only as the footer reference,
    # for support. `professional_line`/`agenda_line` arrive pre-rendered
    # (empty when unknown), the same flat-template rule as the lines below.
    "appointment_booked_clinic": EmailTemplate(
        subject="Nova consulta marcada — {when}",
        body=(
            "Olá!\n\n"
            "Uma consulta foi marcada na {clinic_name}:\n\n"
            "{professional_line}"
            "Serviço: {service}\n"
            "Quando: {when}\n"
            "{insurance_line}"
            "{unit_line}"
            "\n"
            "{agenda_line}"
            "— Equipe SecretarIA\n\n"
            "Ref.: {appointment_id}"
        ),
    ),
    # A7: the PATIENT cancelled or moved through the conversation
    # (plugins/appointment_change_notifications.py) - the counterpart of the
    # "marcada" mails above, with the same stances: the clinic's mail names the
    # doctor, not the patient, and keeps the id only as the footer reference; the
    # doctor's names the patient, as the booking mail does; the patient's carries
    # no staff link. `when`/`previous_line` are in the clinic's timezone and every
    # `*_line` arrives pre-rendered (empty when there is nothing to say). There is
    # no "remarcada" mail for the doctor: a move already sends them
    # `appointment_changed_professional` above.
    "appointment_cancelled_clinic": EmailTemplate(
        subject="Consulta cancelada — {when}",
        body=(
            "Olá!\n\n"
            "Um paciente cancelou uma consulta na {clinic_name}, pela conversa com a "
            "SecretarIA:\n\n"
            "{professional_line}"
            "Serviço: {service}\n"
            "Quando: {when}\n"
            "\n"
            "{agenda_line}"
            "— Equipe SecretarIA\n\n"
            "Ref.: {appointment_id}"
        ),
    ),
    "appointment_cancelled_professional": EmailTemplate(
        subject="Consulta cancelada — {when}",
        body=(
            "Olá, {professional_name}!\n\n"
            "Um paciente cancelou uma consulta com você pela SecretarIA:\n\n"
            "Paciente: {patient_name}\n"
            "Serviço: {service}\n"
            "Quando: {when}\n"
            "\n"
            "{agenda_line}"
            "— Equipe SecretarIA"
        ),
    ),
    "appointment_cancelled_patient": EmailTemplate(
        subject="Consulta cancelada — {when}",
        body=(
            "Olá!\n\n"
            "Sua consulta na {clinic_name} foi cancelada, como você pediu:\n\n"
            "{professional_line}"
            "Serviço: {service}\n"
            "Quando: {when}\n"
            "\n"
            "Se quiser marcar um novo horário, é só falar com a gente pela conversa da "
            "clínica.\n\n"
            "— {clinic_name}"
        ),
    ),
    "appointment_rescheduled_clinic": EmailTemplate(
        subject="Consulta remarcada — {when}",
        body=(
            "Olá!\n\n"
            "Um paciente remarcou uma consulta na {clinic_name}, pela conversa com a "
            "SecretarIA:\n\n"
            "{professional_line}"
            "Serviço: {service}\n"
            "Novo horário: {when}\n"
            "{previous_line}"
            "\n"
            "{agenda_line}"
            "— Equipe SecretarIA\n\n"
            "Ref.: {appointment_id}"
        ),
    ),
    "appointment_rescheduled_patient": EmailTemplate(
        subject="Consulta remarcada — {when}",
        body=(
            "Olá!\n\n"
            "Sua consulta na {clinic_name} foi remarcada:\n\n"
            "{professional_line}"
            "Serviço: {service}\n"
            "Novo horário: {when}\n"
            "{previous_line}"
            "\n"
            "{calendar_line}"
            "— {clinic_name}"
        ),
    ),
    # TASK-032 R2: a Portal patient's appointment reminder (workers/reminder_engine.py).
    # `reminder_text` is services/reminder_text.py::build_reminder_body - the very
    # words the chat shows; `link_line` arrives pre-rendered (the clinic invite
    # link, or a sentence when BRAIN_MESSAGE_PUBLIC_URL is unset). Nothing beyond
    # what the patient already received when booking.
    "appointment_reminder_patient": EmailTemplate(
        subject="Lembrete de consulta — {when}",
        body=(
            "Olá!\n\n"
            "{reminder_text}\n\n"
            "Para confirmar, cancelar ou falar com a {clinic_name}, abra a sua conversa:\n"
            "{link_line}\n"
            "— {clinic_name}"
        ),
    ),
    # TASK-032 R4: a Portal patient got a message typed by the clinic. The text
    # itself is NEVER put in the e-mail (it may carry clinical content): the mail
    # only says there is something to read and links to the conversation.
    "clinic_message_patient": EmailTemplate(
        subject="Nova mensagem de {clinic_name}",
        body=(
            "Olá!\n\n"
            "Você recebeu uma nova mensagem da {clinic_name}.\n\n"
            "Para ler e responder, abra a sua conversa:\n"
            "{link_line}\n\n"
            "— {clinic_name}"
        ),
    ),
    # TASK-101 (owner decisions 1 and 3): the clinic had left this consultation "em aberto" and
    # another patient booked the slot. Only "cancelled" + "quer remarcar?" - no reason, no
    # doctor's text. `link_line` arrives pre-rendered (the Portal link, or a sentence).
    "open_slot_taken_patient": EmailTemplate(
        subject="Sua consulta foi cancelada — {clinic_name}",
        body=(
            "Olá!\n\n"
            "Sua consulta de {when} na {clinic_name} foi cancelada.\n\n"
            "Quer remarcar? Abra a sua conversa com a clínica:\n"
            "{link_line}\n\n"
            "— {clinic_name}"
        ),
    ),
    # The same, when the patient had PAID the sinal: remarcar or receber o sinal de volta.
    "open_slot_taken_paid_patient": EmailTemplate(
        subject="Sua consulta foi cancelada — {clinic_name}",
        body=(
            "Olá!\n\n"
            "Sua consulta de {when} na {clinic_name} foi cancelada.\n\n"
            "Como você já pagou o sinal, escolha na sua conversa com a clínica se quer remarcar "
            "ou receber o sinal de volta:\n"
            "{link_line}\n\n"
            "— {clinic_name}"
        ),
    ),
    # TASK-085 R (D-R14): the clinic changed a price and this consultation's sinal moves. NO
    # amount in the e-mail: it is computed when the patient OPENS the link (the price in force
    # then), and the first message of the conversation is the action (Pix, refund question, ...).
    # `link_line` arrives pre-rendered (the Portal link, or a sentence when the URL is unset).
    "price_change_patient": EmailTemplate(
        subject="O valor da sua consulta mudou — {clinic_name}",
        body=(
            "Olá!\n\n"
            "A {clinic_name} atualizou o valor de {service}, da sua consulta de {when}. "
            "Isso muda o sinal.\n\n"
            "Para ver o que muda e resolver, abra a sua conversa:\n"
            "{link_line}\n\n"
            "— {clinic_name}"
        ),
    ),
    "professional_invite": EmailTemplate(
        subject="Você foi convidado(a) para a equipe da {clinic_name} no SecretarIA",
        body=(
            "Olá, {name}!\n\n"
            "Você foi adicionado(a) à equipe da {clinic_name} no SecretarIA, o assistente "
            "de agendamento por WhatsApp da clínica.\n\n"
            "Para definir sua senha e acessar o painel, clique no link abaixo:\n"
            "{link}\n\n"
            "Este link é de uso único e expira em 72 horas.\n\n"
            "— Equipe SecretarIA"
        ),
    ),
    "staff_temporary_password": EmailTemplate(
        subject="Bem-vindo(a) à equipe da {clinic_name} — Brain",
        body=(
            "Olá, {name}!\n\nBem-vindo(a) à equipe da {clinic_name}.\n\n"
            "Seu e-mail de acesso: {email}\nSua senha temporária: {temporary_password}\n\n"
            "Acesse o portal: {login_url}\n\n"
            "No primeiro acesso, você deverá criar sua senha pessoal antes de usar o portal. "
            "A senha temporária expira em 72 horas. Não compartilhe sua senha.\n\n— Equipe Brain"
        ),
    ),
    "password_reset": EmailTemplate(
        subject="Redefinição de senha — SecretarIA",
        body=(
            "Olá, {name}!\n\n"
            "Recebemos um pedido para redefinir a senha da sua conta.\n\n"
            "Para escolher uma nova senha, clique no link abaixo:\n"
            "{link}\n\n"
            "Este link é de uso único e expira em {ttl_minutes} minutos.\n\n"
            "Se você não pediu essa redefinição, pode ignorar este e-mail — sua senha "
            "continua a mesma.\n\n"
            "— Equipe SecretarIA"
        ),
    ),
    # The patient-portal login code — brain-api's `/patient-access/request-otp`
    # (api/patient_access.py::_OTP_EMAIL_TEMPLATE). ONLY `code` and `ttl_minutes`
    # arrive, and deliberately so: `request-otp` answers identically whether or not
    # the clinic exists or has Brain-Message on, so naming the clinic here would leak
    # in the inbox exactly what that endpoint refuses to leak in its response.
    "patient_access_otp": EmailTemplate(
        subject="Seu código de acesso — SecretarIA",
        body=(
            "Olá!\n\n"
            "Seu código para entrar na conversa com a clínica é:\n\n"
            "{code}\n\n"
            "Ele expira em {ttl_minutes} minutos e só pode ser usado uma vez.\n\n"
            "Se você não pediu esse código, pode ignorar este e-mail — ninguém entra "
            "na conversa sem ele.\n\n"
            "— Equipe SecretarIA"
        ),
    ),
    "retry_nudge_atividade_insuficiente": EmailTemplate(
        subject="Seu número no WhatsApp ainda está ganhando histórico",
        body=(
            "Olá!\n\n"
            "Seu número do WhatsApp na {clinic_name} ainda está ganhando histórico — é "
            "assim que o WhatsApp confirma que o número está realmente em uso antes de "
            "liberar a ativação automática da SecretarIA.\n\n"
            "Isso é normal e não exige nenhuma ação sua agora: continue usando o número "
            "normalmente, mandando e recebendo mensagens, e tentaremos novamente em breve.\n\n"
            "— Equipe SecretarIA"
        ),
    ),
    "retry_nudge_numero_em_outro_bsp": EmailTemplate(
        subject="Seu número precisa ser liberado de outro provedor",
        body=(
            "Olá!\n\n"
            "Identificamos que o número informado para a {clinic_name} já está vinculado a "
            "outro provedor de WhatsApp Business (BSP). Para conectar à SecretarIA, é "
            "preciso primeiro liberá-lo do provedor atual.\n\n"
            "Assim que o número estiver liberado, volte à tela de ativação e tente "
            "novamente — vamos continuar tentando automaticamente também.\n\n"
            "— Equipe SecretarIA"
        ),
    ),
    "retry_nudge_sem_acesso_admin_waba": EmailTemplate(
        subject="Precisamos de acesso de administrador à sua conta do WhatsApp Business",
        body=(
            "Olá!\n\n"
            "Para concluir a ativação da {clinic_name} no SecretarIA, é necessário ter "
            "acesso de administrador à conta do WhatsApp Business (WABA) vinculada à sua "
            "página do Facebook.\n\n"
            "Peça a quem administra a página para te conceder esse acesso e depois volte "
            "à tela de ativação para tentar novamente.\n\n"
            "— Equipe SecretarIA"
        ),
    ),
    "retry_nudge_sem_pagina_facebook": EmailTemplate(
        subject="Falta criar uma página no Facebook para ativar seu número",
        body=(
            "Olá!\n\n"
            "Para ativar o WhatsApp Business da {clinic_name} é necessário ter uma página "
            "no Facebook vinculada à conta. Ainda não encontramos uma página associada ao "
            "seu cadastro.\n\n"
            "Crie (ou vincule) uma página do Facebook e volte à tela de ativação para "
            "tentar novamente.\n\n"
            "— Equipe SecretarIA"
        ),
    ),
    "retry_nudge_outro": EmailTemplate(
        subject="Ainda não conseguimos ativar seu número no WhatsApp",
        body=(
            "Olá!\n\n"
            "Ainda não conseguimos concluir a ativação do WhatsApp da {clinic_name} no "
            "SecretarIA. Vamos continuar tentando automaticamente — mas se preferir, você "
            "pode revisar os dados na tela de ativação e tentar novamente a qualquer "
            "momento.\n\n"
            "Se o problema persistir, responda este e-mail que nossa equipe ajuda a "
            "resolver.\n\n"
            "— Equipe SecretarIA"
        ),
    ),
    "connection_success": EmailTemplate(
        subject="Seu WhatsApp foi conectado à SecretarIA!",
        body=(
            "Boas notícias!\n\n"
            "O número do WhatsApp da {clinic_name} foi conectado com sucesso à "
            "SecretarIA. Nos próximos minutos finalizamos a sincronização e, assim que a "
            "configuração (horários, serviços e agenda) estiver completa, sua secretária "
            "virtual entra no ar automaticamente.\n\n"
            "— Equipe SecretarIA"
        ),
    ),
    "config_reminder_pre_connection": EmailTemplate(
        subject="Falta pouco para sua secretária virtual entrar no ar",
        body=(
            "Olá!\n\n"
            "Notamos que a configuração da {clinic_name} no SecretarIA ainda não está "
            "completa (agenda, horários ou serviços) e o número do WhatsApp também ainda "
            "não foi conectado.\n\n"
            "Complete os dois passos no painel quando puder — assim que ambos estiverem "
            "prontos, sua secretária virtual começa a atender automaticamente.\n\n"
            "— Equipe SecretarIA"
        ),
    ),
    "config_reminder_connected": EmailTemplate(
        subject="Finalize a configuração da sua secretária virtual",
        body=(
            "Olá!\n\n"
            "O WhatsApp da {clinic_name} já está conectado, mas a configuração (agenda do "
            "Google, horários de atendimento ou serviços) ainda não está completa.\n\n"
            "Finalize esses dados no painel para que sua secretária virtual comece a "
            "atender os pacientes automaticamente.\n\n"
            "— Equipe SecretarIA"
        ),
    ),
    "closing_email": EmailTemplate(
        subject="Estamos encerrando seu período de ativação",
        body=(
            "Olá!\n\n"
            "Faz um bom tempo que não conseguimos concluir a ativação do WhatsApp da "
            "{clinic_name} no SecretarIA, então vamos parar de enviar lembretes "
            "automáticos por enquanto.\n\n"
            "Se você ainda quiser ativar a secretária virtual, é só voltar à tela de "
            "ativação no painel quando estiver pronto(a) — nada foi perdido, seus dados "
            "continuam salvos.\n\n"
            "— Equipe SecretarIA"
        ),
    ),
    "test_window_expired": EmailTemplate(
        subject="Não conseguimos ativar seu WhatsApp no período de teste",
        body=(
            "Olá!\n\n"
            "O período de teste da {clinic_name} chegou ao fim ({days} dias) e não "
            "conseguimos concluir a ativação do seu número no WhatsApp — a causa mais "
            "comum é a Meta ainda não ter aprovado o número para o WhatsApp "
            "Coexistence, geralmente por atividade baixa nele.\n\n"
            "Fique tranquilo(a): nada foi cobrado e sua assinatura foi cancelada "
            "automaticamente.\n\n"
            "Se quiser tentar de novo, é só reiniciar o período de teste por aqui:\n"
            "{restart_url}\n\n"
            "Se preferir, responda este e-mail que nossa equipe ajuda a resolver.\n\n"
            "— Equipe SecretarIA"
        ),
    ),
    # The one template that is NOT about onboarding/account lifecycle: it tells
    # a professional that a patient just booked with them.
    #
    # Deliberately minimal. SMTP is cleartext-in-transit into a mailbox this
    # product does not control, so the body carries only what the doctor needs
    # to RECOGNISE the appointment and open the agenda — never the patient's
    # phone number, never a price, never anything clinical.
    #
    # TWO agenda links, deliberately, because they open different things:
    # `agenda_line` is the unified portal's agenda (derived from
    # `BRAIN_MESSAGE_PUBLIC_URL`) and `calendar_line` is the
    # event itself on the clinic's Google Calendar (`Appointment.
    # google_event_link`, Google's private `htmlLink`). The second is only
    # ever right for someone who OWNS that calendar — which the professional
    # does and a patient does not (patients get
    # services/calendar.py::build_patient_calendar_link instead). Either can
    # be missing, so both are optional lines.
    #
    # `insurance_line`, `agenda_line` and `calendar_line` all arrive
    # PRE-RENDERED from the caller (empty string when there is nothing to say)
    # rather than being conditionalised here, because `EmailTemplate` is a
    # flat `str.format_map` pair with no branching.
    "appointment_booked_professional": EmailTemplate(
        subject="Nova consulta marcada — {when}",
        body=(
            "Olá, {professional_name}!\n\n"
            "Uma nova consulta foi marcada com você pela SecretarIA:\n\n"
            "Paciente: {patient_name}\n"
            "Serviço: {service}\n"
            "Quando: {when}\n"
            "{insurance_line}"
            "{unit_line}"
            "\n"
            "{agenda_line}"
            "{calendar_line}"
            "— Equipe SecretarIA"
        ),
    ),
    # Operational alert: a conversation was handed to a person. Carries NO
    # patient content — only the reason the agent gave (an enum rendered as a
    # sentence). The secretary opens the console to read the chat, same stance
    # as `appointment_booked_professional`.
    #
    # The clinic by NAME and, when STAFF_CONSOLE_URL is set, a link straight to
    # the conversation (`console_line`, pre-rendered by
    # services/handoff_notification.py, which also carries the plain
    # instruction when there is no link). It used to print the tenant and
    # conversation UUIDs as if they were information; the conversation id is
    # now only the footer reference.
    "human_handoff_alert": EmailTemplate(
        subject="Conversa aguardando atendimento humano — {clinic_name}",
        body=(
            "Olá!\n\n"
            "Uma conversa na {clinic_name} foi passada para atendimento humano.\n\n"
            "Motivo: {reason}\n\n"
            "{console_line}"
            "— Equipe SecretarIA\n\n"
            "Ref. da conversa: {conversation_id}"
        ),
    ),
}


def is_known_template(template: str) -> bool:
    """Whether `template` is an id this module can actually render.

    Exists so the ENQUEUE side can refuse an unrenderable id up front. The template
    name is otherwise resolved only much later, inside the arq worker, where an
    unknown id becomes `EmailOutcome.UNKNOWN_TEMPLATE` — a WARNING in a different
    process that the calling service never sees. A sibling service that invents an id
    this repo never registered gets a 200 and an e-mail that is never sent; that is
    precisely how brain-api's `patient_access_otp` silently dropped every patient
    login code until it was registered above.
    """
    return template in _TEMPLATES


class EmailOutcome(StrEnum):
    """WHY a transactional send did or did not happen.

    The bool `send_transactional_email_message` returns cannot tell "the
    mailer is switched off" from "SMTP just blipped", and a caller that wants
    to RETRY must not retry the first one: no number of attempts turns
    `EMAIL_ENABLED=false` into a delivered email, and treating a deliberate
    kill-switch as a failure would raise an alarm on every booking of every
    clinic that has not enabled mail.

    Only `SEND_FAILED` is worth retrying. `DISABLED` is a configuration
    choice; `UNKNOWN_TEMPLATE` and `RENDER_FAILED` are code defects that will
    reproduce identically on every attempt — they escalate, they do not retry.
    """

    SENT = "sent"
    DISABLED = "disabled"
    UNKNOWN_TEMPLATE = "unknown_template"
    RENDER_FAILED = "render_failed"
    SEND_FAILED = "send_failed"

    @property
    def is_transient(self) -> bool:
        """True iff trying the exact same send again could plausibly succeed."""
        return self is EmailOutcome.SEND_FAILED


async def send_transactional_email_result(to: str, template: str, variables: dict) -> EmailOutcome:
    """Render `template` with `variables` and send it. NEVER raises.

    Same work as `send_transactional_email_message`, but reports WHICH of the
    non-send paths was taken — see `EmailOutcome`. Callers that only need
    "did it go out?" should keep using the bool wrapper below.
    """
    settings = get_settings()
    if not settings.EMAIL_ENABLED or not settings.SMTP_HOST:
        logger.info(
            "transactional_email_noop",
            template=template,
            reason="disabled" if not settings.EMAIL_ENABLED else "smtp_unconfigured",
        )
        return EmailOutcome.DISABLED

    tpl = _TEMPLATES.get(template)
    if tpl is None:
        logger.warning("transactional_email_unknown_template", template=template)
        return EmailOutcome.UNKNOWN_TEMPLATE

    safe_vars = _SafeDict(variables or {})
    try:
        subject = tpl.subject.format_map(safe_vars)
        body = tpl.body.format_map(safe_vars)
    except Exception as exc:
        logger.warning(
            "transactional_email_render_failed", template=template, error_type=type(exc).__name__
        )
        return EmailOutcome.RENDER_FAILED

    try:
        await asyncio.to_thread(_send_transactional_sync, to, subject, body)
    except Exception as exc:
        logger.warning(
            "transactional_email_send_failed", template=template, error_type=type(exc).__name__
        )
        return EmailOutcome.SEND_FAILED

    logger.info("transactional_email_sent", template=template)
    return EmailOutcome.SENT


async def send_transactional_email_message(to: str, template: str, variables: dict) -> bool:
    """Render `template` with `variables` and send it. NEVER raises.

    Returns False (a clean no-op) when: `EMAIL_ENABLED` is off (default),
    `SMTP_HOST` is empty, `template` is not a known id, rendering fails, or
    the SMTP send itself fails. The caller (the `send_transactional_email`
    arq task, workers/tasks.py) always gets a bool — never an exception —
    so a misconfigured or blipping SMTP server can never turn an arq job
    into a retry loop.

    Thin wrapper over `send_transactional_email_result`, for the callers that
    genuinely have nothing different to do per failure reason.
    """
    outcome = await send_transactional_email_result(to, template, variables)
    return outcome is EmailOutcome.SENT
# --- TASK-052: a slot the clinic released with a PAID deposit ----------------------------------
# Builders are pure; senders are SMTP-only, never raise, and return True only when the server
# accepted the message (services/release_offer_dispatch.py gives a claim back otherwise). Bodies
# carry the amount, the slot and links - never the patient's name, phone or e-mail; logs carry
# only the event name. The platform never refunds (D15): the steps tell the CLINIC how to.


def asaas_refund_steps(*, amount_text: str, paid_text: str) -> str:
    paid = f", paga em {paid_text}" if paid_text else ""
    return (
        "Como devolver pelo Asaas:\n"
        f"1. No painel do Asaas, abra Cobranças e encontre a cobrança Pix deste sinal "
        f"({amount_text}{paid}).\n"
        "2. Abra a cobrança e escolha estornar o valor total. Não é preciso digitar chave Pix: o "
        "estorno devolve o dinheiro para a mesma conta de onde o paciente pagou.\n"
        "3. Atenção: o estorno usa o saldo da sua conta no Asaas. Logo depois do pagamento o "
        "valor pode ainda não estar disponível (saldo insuficiente); nesse caso, aguarde a "
        "liberação e tente de novo.\n"
        "4. Guarde o comprovante do estorno.\n"
        "5. Marque a devolução como feita na aba de consultas liberadas. O paciente será "
        "perguntado se recebeu."
    )


def _release_link_line(link: str | None) -> str:
    return f"\n\nConversa com o paciente: {link}" if link else ""


def release_refund_clinic_email(
    *,
    clinic_name: str,
    kind: str,
    no_answer_closed: bool,
    amount_text: str,
    paid_text: str,
    slot_text: str,
    deadline_text: str,
    conversation_link: str | None,
) -> tuple[str, str]:
    """(subject, body) of the clinic's refund notices."""
    pending = f"[SecretarIA] Devolver sinal de {amount_text} — {clinic_name}"
    if kind == "clinic_refund_cancel":
        subject = pending
        lead = (
            f"O paciente da consulta de {slot_text}, cujo horário a clínica liberou, cancelou a "
            f"consulta. O sinal de {amount_text} precisa ser devolvido."
        )
    elif kind == "clinic_refund_noanswer":
        subject = pending
        lead = (
            f"O paciente da consulta de {slot_text}, cujo horário a clínica liberou, não respondeu "
            f"até {deadline_text}. O sinal de {amount_text} precisa ser devolvido."
        )
    elif kind == "clinic_keep_declined":
        subject = (
            f"[SecretarIA] Horário não foi mantido: devolver sinal de {amount_text} — {clinic_name}"
        )
        lead = (
            f"O pedido do paciente para manter o horário de {slot_text} foi recusado ou ficou sem "
            f"decisão da clínica em 24 horas. O sinal de {amount_text} precisa ser devolvido, a "
            "menos que o paciente remarque."
        )
    elif kind == "clinic_refund_day" and no_answer_closed:
        subject = f"[SecretarIA] Prazo vencido: devolva o sinal de {amount_text} — {clinic_name}"
        lead = (
            f"Prazo vencido: 24 horas depois da liberação do horário da consulta de {slot_text}, "
            "o paciente não respondeu e a consulta foi cancelada por falta de resposta. "
            f"Devolva agora o sinal de {amount_text}."
        )
    elif kind == "clinic_refund_day":
        subject = f"[SecretarIA] Lembrete: devolução de sinal pendente — {clinic_name}"
        lead = (
            f"Lembrete da consulta de {slot_text}: confira se o sinal de {amount_text} foi "
            "devolvido e se a devolução foi marcada como feita."
        )
    else:  # clinic_refund_reminder
        subject = f"[SecretarIA] Paciente não recebeu a devolução do sinal — {clinic_name}"
        lead = (
            f"O paciente da consulta de {slot_text} informou que ainda não recebeu a devolução do "
            f"sinal de {amount_text}. Confira o estorno no painel do Asaas."
        )
    body = (
        f"Olá,\n\n{lead}\n\n{asaas_refund_steps(amount_text=amount_text, paid_text=paid_text)}"
        f"{_release_link_line(conversation_link)}\n\n— Equipe SecretarIA"
    )
    return subject, body


def release_keep_request_clinic_email(
    *, clinic_name: str, slot_text: str, decide_by_text: str, conversation_link: str | None
) -> tuple[str, str]:
    subject = f"[SecretarIA] Paciente quer manter o horário de {slot_text} — {clinic_name}"
    body = (
        f"Olá,\n\nO paciente da consulta de {slot_text}, cujo horário a clínica liberou, pediu "
        "para manter o mesmo horário. A decisão é da clínica: na aba de consultas liberadas, "
        "aceite (a consulta volta para a agenda com o sinal já pago, se o horário estiver livre) "
        f"ou recuse (o sinal deverá ser devolvido). Decida até {decide_by_text}; sem decisão, o "
        "pedido é tratado como recusado."
        f"{_release_link_line(conversation_link)}\n\n— Equipe SecretarIA"
    )
    return subject, body


def release_rebooked_clinic_email(
    *,
    clinic_name: str,
    amount_text: str,
    old_slot_text: str,
    new_slot_text: str,
    conversation_link: str | None,
) -> tuple[str, str]:
    subject = f"[SecretarIA] Nova consulta marcada — REMARCADA levando o sinal — {clinic_name}"
    body = (
        f"Olá,\n\nO paciente da consulta de {old_slot_text}, cujo horário a clínica liberou, "
        f"remarcou para {new_slot_text}. O sinal de {amount_text} já pago foi transferido para a "
        "nova consulta: não há reembolso a fazer. NÃO devolva este sinal: ele está em uso. No "
        "momento da remarcação conferimos no Asaas que a cobrança estava paga e sem estorno; se a "
        "clínica estornou depois disso, fale com o paciente."
        f"{_release_link_line(conversation_link)}\n\n— Equipe SecretarIA"
    )
    return subject, body


def refund_check_patient_email(
    *, clinic_name: str, amount_text: str, conversation_link: str | None
) -> tuple[str, str]:
    """To a PORTAL patient only (a WhatsApp patient is asked on WhatsApp)."""
    subject = f"{clinic_name}: confira a devolução do seu sinal"
    where = (
        f"Abra a conversa e toque em Recebido ou Não recebido: {conversation_link}"
        if conversation_link
        else "Abra a conversa com a clínica e toque em Recebido ou Não recebido."
    )
    body = (
        f"Olá,\n\nA clínica {clinic_name} informou que devolveu o seu sinal de {amount_text}. "
        "Confira a sua conta: a devolução vai para a conta de onde saiu o Pix."
        f"\n\n{where}\n\n— {clinic_name}"
    )
    return subject, body


async def _send_release_mail(to_email: str, subject: str, body: str, event: str) -> bool:
    if not get_settings().SMTP_HOST:
        return False
    try:
        await asyncio.to_thread(_send_sync, to_email, subject, body)
    except Exception as exc:
        logger.warning(f"{event}_failed", error_type=type(exc).__name__)
        return False
    logger.info(f"{event}_sent")
    return True


async def send_release_refund_clinic_email(to_email: str, **fields) -> bool:
    subject, body = release_refund_clinic_email(**fields)
    return await _send_release_mail(to_email, subject, body, "release_refund_clinic_email")


async def send_release_keep_request_clinic_email(to_email: str, **fields) -> bool:
    subject, body = release_keep_request_clinic_email(**fields)
    return await _send_release_mail(to_email, subject, body, "release_keep_request_email")


async def send_release_rebooked_clinic_email(to_email: str, **fields) -> bool:
    subject, body = release_rebooked_clinic_email(**fields)
    return await _send_release_mail(to_email, subject, body, "release_rebooked_clinic_email")


async def send_refund_check_patient_email(to_email: str, **fields) -> bool:
    subject, body = refund_check_patient_email(**fields)
    return await _send_release_mail(to_email, subject, body, "refund_check_patient_email")


def release_carry_refused_clinic_email(
    *,
    clinic_name: str,
    check: str,
    amount_text: str,
    slot_text: str,
    conversation_link: str | None,
) -> tuple[str, str]:
    """The patient's "Remarcar" charged a NEW Pix because the old deposit could not be reused
    (owner 2026-10-12). The clinic must refund the old one - never names a bank."""
    subject = (
        f"[SecretarIA] DEVOLVA o sinal anterior ({amount_text}) — paciente remarcou com sinal "
        f"novo — {clinic_name}"
    )
    if check == "refunded":
        why = (
            "O Asaas mostra que o sinal anterior já foi estornado (ou está em estorno). Por isso a "
            "nova consulta pediu um sinal novo."
        )
        todo = "Confira o estorno no Asaas e marque como devolvido na aba de consultas liberadas."
    else:
        why = (
            "Não conseguimos confirmar com o Asaas se o sinal anterior foi devolvido. Por "
            "segurança, a nova consulta pediu um sinal novo: o paciente pode ter pago duas vezes."
        )
        todo = (
            "Devolva o sinal anterior no Asaas (Cobranças > a cobrança paga > Estornar) e marque "
            "como devolvido na aba de consultas liberadas."
        )
    body = (
        f"Olá,\n\nO paciente da consulta de {slot_text}, cujo horário a clínica liberou, remarcou. "
        f"{why}\n\n{todo} Valor do sinal anterior: {amount_text}."
        f"{_release_link_line(conversation_link)}\n\n— Equipe SecretarIA"
    )
    return subject, body


async def send_release_carry_refused_clinic_email(to_email: str, **fields) -> bool:
    subject, body = release_carry_refused_clinic_email(**fields)
    return await _send_release_mail(to_email, subject, body, "release_carry_refused_email")
