import asyncio
import html
import logging
import smtplib
import ssl
import time
from collections.abc import Callable, Sequence
from datetime import date, datetime, timezone
from email.message import EmailMessage

from .candle_store import CandleStore
from .markets import resolve_timezone
from .models import MarketProfile, SignalLogEntry, TimeframeType
from .settings import EmailSettings

logger = logging.getLogger("gabtrade.email")

TEST_COOLDOWN_SECONDS = 15.0
SMTP_TIMEOUT_SECONDS = 10


class EmailAlertError(Exception):
    """Bazowy wyjątek operacji powiadomień e-mail."""


class EmailNotConfiguredError(EmailAlertError):
    """Alerty e-mail są wyłączone lub brakuje wymaganej konfiguracji SMTP."""


class EmailCooldownError(EmailAlertError):
    """Wysłano test zbyt szybko po poprzednim teście."""


class EmailSendError(EmailAlertError):
    """Błąd połączenia lub autoryzacji SMTP (bez ujawniania sekretów)."""


class EmailNotifier:
    """Asynchroniczny nadawca powiadomień e-mail (SMTP SSL/STARTTLS) ze stdlib Pythona."""

    def __init__(
        self,
        settings: EmailSettings,
        *,
        utc_date_provider: Callable[[], date] | None = None,
        monotonic_provider: Callable[[], float] | None = None,
        store: CandleStore | None = None,
    ) -> None:
        self._settings = settings
        self._utc_date_provider = utc_date_provider or (
            lambda: datetime.now(timezone.utc).date()
        )
        self._monotonic = monotonic_provider or time.monotonic
        self._store = store

        self._counter_date: date = self._utc_date_provider()
        self._sent_today: int = (
            self._store.count_email_alerts_for_date(self._counter_date.isoformat())
            if self._store is not None
            else 0
        )
        self._sent_keys: set[str] = set()
        self._last_test_monotonic: float | None = None

    def _roll_daily_counter_if_needed(self) -> None:
        today = self._utc_date_provider()
        if today != self._counter_date:
            self._counter_date = today
            self._sent_today = 0
        if self._store is not None:
            self._sent_today = self._store.count_email_alerts_for_date(today.isoformat())

    def _mask_secret(self, text: str) -> str:
        secret = self._settings.smtp_app_password
        if secret and secret in text:
            return text.replace(secret, "***")
        return text

    def get_status(self) -> dict[str, bool | int]:
        """Zwraca wyłącznie bezpieczne metadane konfiguracji i limitu dziennego."""
        self._roll_daily_counter_if_needed()
        return {
            "enabled": self._settings.enabled,
            "configured": self._settings.is_configured,
            "sent_today": self._sent_today,
            "max_per_day": self._settings.max_per_day,
        }

    def _build_base_message(
        self, subject: str, plain_body: str, html_body: str
    ) -> EmailMessage:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self._settings.smtp_user
        msg["To"] = self._settings.recipient
        msg.set_content(plain_body)
        msg.add_alternative(html_body, subtype="html")
        return msg

    @staticmethod
    def _calc_sl_tp_distances(signal_entry: SignalLogEntry) -> tuple[float, float, float, float]:
        sl_dist = abs(signal_entry.entry - signal_entry.stop_loss)
        tp_dist = abs(signal_entry.take_profit - signal_entry.entry)
        sl_pct = (
            signal_entry.sl_pct
            if signal_entry.sl_pct > 0.0
            else (
                round((sl_dist / signal_entry.entry) * 100.0, 2)
                if signal_entry.entry > 0.0
                else 0.0
            )
        )
        tp_pct = (
            signal_entry.tp_pct
            if signal_entry.tp_pct > 0.0
            else (
                round((tp_dist / signal_entry.entry) * 100.0, 2)
                if signal_entry.entry > 0.0
                else 0.0
            )
        )
        return sl_dist, tp_dist, sl_pct, tp_pct

    @staticmethod
    def _profile_badge_and_rule(
        signal_entry: SignalLogEntry, market_profile: MarketProfile
    ) -> tuple[str | None, str | None, str]:
        pid = signal_entry.profile_id or market_profile.profile_id
        eod = signal_entry.eod_close_utc or market_profile.eod_close_utc or "21:30"
        if pid == "A-INTRADAY":
            return (
                pid,
                f"TYP: A — INTRADAY | Cel 1:{signal_entry.risk_reward:.2f} | "
                f"Zamknij najpóźniej o {eod} UTC (0 nocy / bez swapu)",
                "#0ea5e9",
            )
        if pid == "B-SWING":
            return (
                pid,
                f"TYP: B — SWING | Cel 1:{signal_entry.risk_reward:.2f} | "
                f"Horyzont 1–3 dni (możliwy overnight — sprawdź swap w xStation)",
                "#8b5cf6",
            )
        if pid:
            return (
                pid,
                f"TYP: {pid} | Cel 1:{signal_entry.risk_reward:.2f}",
                "#38bdf8",
            )
        return None, None, "#38bdf8"

    @staticmethod
    def _render_html_header(
        symbol: str,
        side: str,
        timeframe: TimeframeType,
        htf_label: str,
        accent: str,
    ) -> str:
        return (
            f'<table style="width:100%;border-collapse:collapse;margin-bottom:12px;">'
            f"<tr>"
            f'<td style="vertical-align:middle;">'
            f'<h2 style="margin:0;font-size:18px;color:#f8fafc;">GabTrade: {html.escape(symbol)} '
            f'<span style="color:{accent};">{html.escape(side)}</span></h2>'
            f"</td>"
            f'<td style="vertical-align:middle;text-align:right;padding-left:12px;white-space:nowrap;">'
            f'<span style="font-size:12px;color:#94a3b8;">&nbsp;{html.escape(timeframe)} | H1:{html.escape(htf_label)}</span>'
            f"</td>"
            f"</tr>"
            f"</table>"
        )

    def format_signal_email(
        self,
        signal_entry: SignalLogEntry,
        market_profile: MarketProfile,
        htf_bias: str | None,
        timeframe: TimeframeType,
    ) -> EmailMessage:
        """Buduje wiadomość e-mail z parametrami wejścia pod ręczny handel na xStation."""
        side = signal_entry.signal
        htf_label = htf_bias if htf_bias is not None else "OFF"
        digits = market_profile.digits
        sl_dist, tp_dist, sl_pct, tp_pct = self._calc_sl_tp_distances(signal_entry)
        pid, profile_desc, badge_color = self._profile_badge_and_rule(
            signal_entry, market_profile
        )

        warsaw_tz = resolve_timezone("Europe/Warsaw")
        candle_time_str = datetime.fromtimestamp(
            signal_entry.time, tz=warsaw_tz
        ).strftime("%Y-%m-%d %H:%M %Z")

        if pid:
            subject = (
                f"[GABTRADE][{pid}] {signal_entry.symbol} {side} "
                f"({timeframe} | H1:{htf_label})"
            )
        else:
            subject = (
                f"[GABTRADE] {signal_entry.symbol} {side} ({timeframe} | H1:{htf_label}) "
                f"| SL -{sl_pct:.2f}% | TP +{tp_pct:.2f}%"
            )

        plain_lines = [
            f"GabTrade — Nowy sygnał {side} na {signal_entry.symbol}"
            + (f" [{pid}]" if pid else ""),
        ]
        if profile_desc:
            plain_lines.append(profile_desc)
        plain_lines.extend(
            [
                "",
                "Parametry pod kalkulator xStation:",
                f"  Kierunek:      {side}",
                f"  Interwał:      {timeframe}",
                f"  H1 Bias:       {htf_label}",
                f"  Czas świecy:   {candle_time_str}",
                f"  Dystans SL:    -{sl_pct:.2f}% ({sl_dist:.{digits}f})",
                f"  Dystans TP:    +{tp_pct:.2f}% ({tp_dist:.{digits}f})",
                f"  Risk / Reward: 1 : {signal_entry.risk_reward:.2f}",
                "",
                "Poziomy referencyjne Binance:",
                f"  Entry:         {signal_entry.entry:.{digits}f}",
                f"  Stop Loss:     {signal_entry.stop_loss:.{digits}f}",
                f"  Take Profit:   {signal_entry.take_profit:.{digits}f}",
                "",
                f"Strategia: {signal_entry.strategy} (pewność {round(signal_entry.confidence * 100)}%)",
                f"Powód: {signal_entry.reason}",
            ]
        )
        plain_body = "\n".join(plain_lines)

        accent = "#16a34a" if side == "BUY" else "#dc2626"
        header_html = self._render_html_header(
            signal_entry.symbol, side, timeframe, htf_label, accent
        )
        badge_html = (
            f'<div style="background:#0f172a;border-left:4px solid {badge_color};'
            f'border-radius:6px;padding:10px 12px;margin-bottom:12px;font-size:12px;'
            f'color:#f8fafc;font-weight:700;">{html.escape(profile_desc)}</div>'
            if profile_desc
            else ""
        )
        html_body = f"""<!doctype html>
<html lang="pl">
  <body style="font-family:Arial,sans-serif;background:#0f172a;color:#e2e8f0;padding:16px;">
    <div style="max-width:560px;margin:0 auto;background:#1e293b;border-radius:10px;padding:18px;border:1px solid #334155;">
      {header_html}
      {badge_html}
      <p style="margin:0 0 12px;font-size:12px;color:#cbd5e1;">Czas świecy (Warszawa): <strong>{html.escape(candle_time_str)}</strong></p>
      <div style="background:#0f172a;border:1px solid #334155;border-radius:8px;padding:12px;margin-bottom:12px;">
        <div style="font-size:12px;color:#94a3b8;text-transform:uppercase;margin-bottom:8px;">Kalkulator xStation (dystanse)</div>
        <table style="width:100%;border-collapse:collapse;font-size:14px;">
          <tr>
            <td style="padding:4px 0;color:#94a3b8;">Dystans SL</td>
            <td style="padding:4px 0;text-align:right;color:#f87171;font-weight:700;">-{sl_pct:.2f}% ({sl_dist:.{digits}f})</td>
          </tr>
          <tr>
            <td style="padding:4px 0;color:#94a3b8;">Dystans TP</td>
            <td style="padding:4px 0;text-align:right;color:#4ade80;font-weight:700;">+{tp_pct:.2f}% ({tp_dist:.{digits}f})</td>
          </tr>
          <tr>
            <td style="padding:4px 0;color:#94a3b8;">Risk / Reward</td>
            <td style="padding:4px 0;text-align:right;color:#f8fafc;font-weight:700;">1 : {signal_entry.risk_reward:.2f}</td>
          </tr>
        </table>
      </div>
      <div style="background:#0f172a;border:1px solid #334155;border-radius:8px;padding:12px;margin-bottom:12px;">
        <div style="font-size:12px;color:#94a3b8;text-transform:uppercase;margin-bottom:8px;">Poziomy referencyjne Binance</div>
        <table style="width:100%;border-collapse:collapse;font-size:13px;">
          <tr><td style="padding:3px 0;color:#94a3b8;">Entry</td><td style="text-align:right;color:#38bdf8;font-weight:700;">{signal_entry.entry:.{digits}f}</td></tr>
          <tr><td style="padding:3px 0;color:#94a3b8;">Stop Loss</td><td style="text-align:right;color:#f87171;">{signal_entry.stop_loss:.{digits}f}</td></tr>
          <tr><td style="padding:3px 0;color:#94a3b8;">Take Profit</td><td style="text-align:right;color:#4ade80;">{signal_entry.take_profit:.{digits}f}</td></tr>
        </table>
      </div>
      <p style="margin:0;font-size:12px;color:#94a3b8;">{html.escape(signal_entry.strategy)} ({round(signal_entry.confidence * 100)}%) — {html.escape(signal_entry.reason)}</p>
    </div>
  </body>
</html>"""
        return self._build_base_message(subject, plain_body, html_body)

    def format_combined_signal_email(
        self,
        signal_a: SignalLogEntry,
        signal_b: SignalLogEntry,
        market_profile: MarketProfile,
        htf_bias: str | None,
        timeframe: TimeframeType,
    ) -> EmailMessage:
        """Buduje zbiorczy e-mail [A+B] dla jednoczesnych sygnałów A-INTRADAY i B-SWING."""
        side = signal_a.signal
        htf_label = htf_bias if htf_bias is not None else "OFF"
        digits = market_profile.digits
        sl_dist, tp_a_dist, sl_pct, tp_a_pct = self._calc_sl_tp_distances(signal_a)
        _, tp_b_dist, _, tp_b_pct = self._calc_sl_tp_distances(signal_b)
        eod_utc = signal_a.eod_close_utc or "21:30"

        warsaw_tz = resolve_timezone("Europe/Warsaw")
        candle_time_str = datetime.fromtimestamp(
            signal_a.time, tz=warsaw_tz
        ).strftime("%Y-%m-%d %H:%M %Z")

        subject = (
            f"[GABTRADE][A+B] {signal_a.symbol} {side} ({timeframe} | H1:{htf_label})"
        )

        plain_body = "\n".join(
            [
                f"GabTrade — Zbiorczy sygnał [A+B] {side} na {signal_a.symbol}",
                f"Interwał: {timeframe} | H1 Bias: {htf_label} | Czas świecy: {candle_time_str}",
                "",
                "Wspólne poziomy wejścia i ryzyka (kalkulator xStation):",
                f"  Entry:       {signal_a.entry:.{digits}f}",
                f"  Stop Loss:   {signal_a.stop_loss:.{digits}f} (-{sl_pct:.2f}% / {sl_dist:.{digits}f} pkt)",
                "",
                "WARIANT A — INTRADAY:",
                f"  Cel (R:R):   1:{signal_a.risk_reward:.2f}",
                f"  TP:          {signal_a.take_profit:.{digits}f} (+{tp_a_pct:.2f}% / +{tp_a_dist:.{digits}f} pkt)",
                f"  Reguła:      Zamknij do {eod_utc} UTC (0 swapu)",
                "",
                "WARIANT B — SWING:",
                f"  Cel (R:R):   1:{signal_b.risk_reward:.2f}",
                f"  TP:          {signal_b.take_profit:.{digits}f} (+{tp_b_pct:.2f}% / +{tp_b_dist:.{digits}f} pkt)",
                "  Reguła:      Horyzont 1–3 dni (możliwy overnight)",
                "",
                f"Strategia: {signal_a.strategy} (pewność {round(signal_a.confidence * 100)}%)",
                f"Powód: {signal_a.reason}",
            ]
        )

        accent = "#16a34a" if side == "BUY" else "#dc2626"
        header_html = self._render_html_header(
            signal_a.symbol, side, timeframe, htf_label, accent
        )
        html_body = f"""<!doctype html>
<html lang="pl">
  <body style="font-family:Arial,sans-serif;background:#0f172a;color:#e2e8f0;padding:16px;">
    <div style="max-width:580px;margin:0 auto;background:#1e293b;border-radius:10px;padding:18px;border:1px solid #334155;">
      {header_html}
      <div style="background:#0f172a;border-left:4px solid #38bdf8;border-radius:6px;padding:8px 12px;margin-bottom:12px;font-size:12px;color:#f8fafc;font-weight:700;">
        SYGNAŁ ZBIORCZY A+B — aktywne oba warianty na tej samej świecy
      </div>
      <p style="margin:0 0 12px;font-size:12px;color:#cbd5e1;">Czas świecy (Warszawa): <strong>{html.escape(candle_time_str)}</strong></p>

      <div style="background:#0f172a;border:1px solid #334155;border-radius:8px;padding:12px;margin-bottom:12px;">
        <div style="font-size:12px;color:#94a3b8;text-transform:uppercase;margin-bottom:8px;">Wspólne Entry i Stop Loss (xStation)</div>
        <table style="width:100%;border-collapse:collapse;font-size:13px;">
          <tr><td style="padding:3px 0;color:#94a3b8;">Entry</td><td style="text-align:right;color:#38bdf8;font-weight:700;">{signal_a.entry:.{digits}f}</td></tr>
          <tr><td style="padding:3px 0;color:#94a3b8;">Stop Loss</td><td style="text-align:right;color:#f87171;font-weight:700;">{signal_a.stop_loss:.{digits}f} (-{sl_pct:.2f}% / {sl_dist:.{digits}f} pkt)</td></tr>
        </table>
      </div>

      <div style="background:#0f172a;border:1px solid #0ea5e9;border-radius:8px;padding:12px;margin-bottom:10px;">
        <div style="font-size:12px;color:#38bdf8;font-weight:700;text-transform:uppercase;margin-bottom:6px;">WARIANT A — INTRADAY (1:{signal_a.risk_reward:.2f})</div>
        <table style="width:100%;border-collapse:collapse;font-size:13px;">
          <tr><td style="padding:3px 0;color:#94a3b8;">Take Profit</td><td style="text-align:right;color:#4ade80;font-weight:700;">{signal_a.take_profit:.{digits}f} (+{tp_a_pct:.2f}% / +{tp_a_dist:.{digits}f} pkt)</td></tr>
          <tr><td style="padding:3px 0;color:#94a3b8;">Reguła wyjścia</td><td style="text-align:right;color:#e2e8f0;font-weight:600;">Zamknij do {html.escape(eod_utc)} UTC (0 swapu)</td></tr>
        </table>
      </div>

      <div style="background:#0f172a;border:1px solid #8b5cf6;border-radius:8px;padding:12px;margin-bottom:12px;">
        <div style="font-size:12px;color:#a78bfa;font-weight:700;text-transform:uppercase;margin-bottom:6px;">WARIANT B — SWING (1:{signal_b.risk_reward:.2f})</div>
        <table style="width:100%;border-collapse:collapse;font-size:13px;">
          <tr><td style="padding:3px 0;color:#94a3b8;">Take Profit</td><td style="text-align:right;color:#4ade80;font-weight:700;">{signal_b.take_profit:.{digits}f} (+{tp_b_pct:.2f}% / +{tp_b_dist:.{digits}f} pkt)</td></tr>
          <tr><td style="padding:3px 0;color:#94a3b8;">Reguła wyjścia</td><td style="text-align:right;color:#e2e8f0;font-weight:600;">Horyzont 1–3 dni (możliwy overnight)</td></tr>
        </table>
      </div>

      <p style="margin:0;font-size:12px;color:#94a3b8;">{html.escape(signal_a.strategy)} ({round(signal_a.confidence * 100)}%) — {html.escape(signal_a.reason)}</p>
    </div>
  </body>
</html>"""
        return self._build_base_message(subject, plain_body, html_body)

    def format_close_email(
        self,
        signal_entry: SignalLogEntry,
        market_profile: MarketProfile,
        timeframe: TimeframeType,
        *,
        is_gap_recovery: bool = False,
    ) -> EmailMessage:
        """Buduje jednoznaczny e-mail statusowy o zamknięciu pozycji (WIN/LOSS/BE/EOD_CLOSE)."""
        digits = market_profile.digits
        pnl_r = signal_entry.pnl_r if signal_entry.pnl_r is not None else 0.0
        pnl_pts = signal_entry.pnl_points if signal_entry.pnl_points is not None else 0.0
        exit_px = (
            f"{signal_entry.exit_price:.{digits}f}"
            if signal_entry.exit_price is not None
            else "—"
        )
        warsaw_tz = resolve_timezone("Europe/Warsaw")
        opened_str = datetime.fromtimestamp(signal_entry.time, tz=warsaw_tz).strftime(
            "%Y-%m-%d %H:%M %Z"
        )
        closed_ts = (
            signal_entry.closed_at
            or signal_entry.resolved_time
            or signal_entry.time
        )
        closed_str = datetime.fromtimestamp(closed_ts, tz=warsaw_tz).strftime(
            "%Y-%m-%d %H:%M %Z"
        )

        pid = signal_entry.profile_id or market_profile.profile_id
        profile_display = (
            signal_entry.profile_label
            or market_profile.profile_label
            or pid
            or "DOMYŚLNY"
        )
        update_tag = "UPDATE - NOC" if is_gap_recovery else "UPDATE"
        prefix = (
            f"[GABTRADE][{update_tag}][{pid}]"
            if pid
            else f"[GABTRADE][{update_tag}]"
        )
        subject = (
            f"{prefix} {signal_entry.symbol} {signal_entry.signal} "
            f"zamknięty: {signal_entry.outcome} ({pnl_r:+.2f}R)"
        )

        recovery_note = (
            "Zamknięcie nastąpiło podczas wyłączonego/uśpionego PC (wykryto przy nadrabianiu przerwy)."
            if is_gap_recovery
            else None
        )
        slot_label = pid or "domyślnego"
        slot_notice = f"Slot profilu {slot_label} jest znów wolny i gotowy na kolejne sygnały."

        plain_lines = [
            f"GabTrade — Status zamknięcia pozycji {signal_entry.symbol} {signal_entry.signal}",
            f"Profil:            {profile_display}",
            f"Interwał:          {timeframe}",
            f"Wynik:             {signal_entry.outcome} | {pnl_r:+.2f}R ({pnl_pts:+.{digits}f} pkt)",
            f"Entry:             {signal_entry.entry:.{digits}f}",
            f"Exit:              {exit_px}",
            f"Czas otwarcia:     {opened_str}",
            f"Czas zamknięcia:   {closed_str}",
        ]
        if recovery_note:
            plain_lines.append(f"Tryb odzyskiwania: {recovery_note}")
        plain_lines.extend(["", slot_notice])
        plain_body = "\n".join(plain_lines)

        if signal_entry.outcome == "WIN" or (
            signal_entry.outcome == "EOD_CLOSE" and pnl_r > 0
        ):
            color = "#4ade80"
        elif signal_entry.outcome == "LOSS" or (
            signal_entry.outcome == "EOD_CLOSE" and pnl_r < 0
        ):
            color = "#f87171"
        else:
            color = "#38bdf8"

        recovery_html = (
            f'<div style="background:#0f172a;border-left:4px solid #f59e0b;border-radius:6px;'
            f'padding:8px 12px;margin:10px 0;font-size:12px;color:#fde68a;">'
            f"{html.escape(recovery_note)}</div>"
            if recovery_note
            else ""
        )
        html_body = f"""<!doctype html>
<html lang="pl">
  <body style="font-family:Arial,sans-serif;background:#0f172a;color:#e2e8f0;padding:16px;">
    <div style="max-width:540px;margin:0 auto;background:#1e293b;border-radius:10px;padding:18px;border:1px solid #334155;">
      <h3 style="margin:0 0 8px;color:{color};">[{html.escape(update_tag)}] {html.escape(signal_entry.symbol)} {html.escape(signal_entry.signal)} — {html.escape(signal_entry.outcome)} ({pnl_r:+.2f}R)</h3>
      <p style="margin:0 0 10px;font-size:12px;color:#94a3b8;">Profil: <strong style="color:#f8fafc;">{html.escape(profile_display)}</strong> | Interwał: {html.escape(timeframe)}</p>
      {recovery_html}
      <div style="background:#0f172a;border:1px solid #334155;border-radius:8px;padding:12px;margin-bottom:12px;">
        <table style="width:100%;border-collapse:collapse;font-size:13px;">
          <tr><td style="padding:3px 0;color:#94a3b8;">Entry</td><td style="text-align:right;color:#38bdf8;font-weight:700;">{signal_entry.entry:.{digits}f}</td></tr>
          <tr><td style="padding:3px 0;color:#94a3b8;">Exit</td><td style="text-align:right;color:{color};font-weight:700;">{html.escape(exit_px)}</td></tr>
          <tr><td style="padding:3px 0;color:#94a3b8;">Wynik</td><td style="text-align:right;color:{color};font-weight:700;">{pnl_r:+.2f}R ({pnl_pts:+.{digits}f} pkt)</td></tr>
          <tr><td style="padding:3px 0;color:#94a3b8;">Otwarcie</td><td style="text-align:right;color:#cbd5e1;">{html.escape(opened_str)}</td></tr>
          <tr><td style="padding:3px 0;color:#94a3b8;">Zamknięcie</td><td style="text-align:right;color:#f8fafc;font-weight:600;">{html.escape(closed_str)}</td></tr>
        </table>
      </div>
      <div style="background:#0f172a;border-left:4px solid #22c55e;border-radius:6px;padding:8px 12px;font-size:12px;color:#e2e8f0;">
        {html.escape(slot_notice)}
      </div>
    </div>
  </body>
</html>"""
        return self._build_base_message(subject, plain_body, html_body)

    def _send_message_sync(self, msg: EmailMessage) -> None:
        host = self._settings.smtp_host.strip()
        port = self._settings.smtp_port
        user = self._settings.smtp_user.strip()
        password = self._settings.smtp_app_password.strip()
        ssl_ctx = ssl.create_default_context()

        if port == 465:
            with smtplib.SMTP_SSL(
                host, port, timeout=SMTP_TIMEOUT_SECONDS, context=ssl_ctx
            ) as server:
                server.login(user, password)
                server.send_message(msg)
        elif port == 587:
            with smtplib.SMTP(host, port, timeout=SMTP_TIMEOUT_SECONDS) as server:
                server.ehlo()
                server.starttls(context=ssl_ctx)
                server.ehlo()
                server.login(user, password)
                server.send_message(msg)
        else:
            raise ValueError(f"Nieobsługiwany port SMTP: {port} (obsługiwane: 465, 587)")

    def _is_duplicate_key(self, dedup_key: str) -> bool:
        if dedup_key in self._sent_keys:
            return True
        if self._store is not None and self._store.has_email_alert(dedup_key):
            self._sent_keys.add(dedup_key)
            return True
        return False

    def _reserve_send_slot(self, dedup_key: str) -> bool:
        if not self._settings.enabled or not self._settings.is_configured:
            return False
        if self._is_duplicate_key(dedup_key):
            return False

        self._roll_daily_counter_if_needed()
        if self._sent_today >= self._settings.max_per_day:
            logger.warning(
                "Przekroczono dzienny limit alertów e-mail (%s/%s) — pomijam %s",
                self._sent_today,
                self._settings.max_per_day,
                dedup_key,
            )
            return False

        self._sent_keys.add(dedup_key)
        self._sent_today += 1
        return True

    def _commit_send(
        self,
        dedup_key: str,
        *,
        kind: str,
        symbol: str,
        profile_id: str | None,
    ) -> None:
        if self._store is not None:
            today_str = self._utc_date_provider().isoformat()
            self._store.record_email_alert(
                dedup_key,
                today_str,
                kind=kind,
                symbol=symbol,
                profile_id=profile_id,
            )
            self._sent_today = self._store.count_email_alerts_for_date(today_str)

    def _rollback_send_slot(self, dedup_key: str) -> None:
        self._sent_keys.discard(dedup_key)
        if self._store is not None:
            self._sent_today = self._store.count_email_alerts_for_date(
                self._utc_date_provider().isoformat()
            )
        else:
            self._sent_today = max(0, self._sent_today - 1)

    async def notify_signal(
        self,
        signal_entry: SignalLogEntry,
        market_profile: MarketProfile,
        htf_bias: str | None,
        timeframe: TimeframeType,
    ) -> bool:
        """Wysyła e-mail o nowym sygnale w tle z deduplikacją per profil i limitem dziennym."""
        if not market_profile.signals_enabled:
            return False
        profile_key = signal_entry.profile_id or market_profile.profile_id or "DEFAULT"
        dedup_key = (
            f"open:{signal_entry.symbol}:{profile_key}:{signal_entry.signal}:{signal_entry.time}"
        )
        if not self._reserve_send_slot(dedup_key):
            return False

        msg = self.format_signal_email(
            signal_entry=signal_entry,
            market_profile=market_profile,
            htf_bias=htf_bias,
            timeframe=timeframe,
        )
        try:
            await asyncio.to_thread(self._send_message_sync, msg)
            self._commit_send(
                dedup_key,
                kind="open",
                symbol=signal_entry.symbol,
                profile_id=profile_key,
            )
            logger.info(
                "Wysłano alert e-mail: %s [%s] %s (%s)",
                signal_entry.symbol,
                profile_key,
                signal_entry.signal,
                timeframe,
            )
            return True
        except Exception as exc:
            self._rollback_send_slot(dedup_key)
            safe_err = self._mask_secret(str(exc))
            logger.warning(
                "Błąd wysyłki alertu e-mail dla %s (%s): %s",
                signal_entry.symbol,
                type(exc).__name__,
                safe_err,
            )
            return False

    async def notify_combined_signals(
        self,
        signal_a: SignalLogEntry,
        signal_b: SignalLogEntry,
        market_profile: MarketProfile,
        htf_bias: str | None,
        timeframe: TimeframeType,
    ) -> bool:
        """Wysyła pojedynczy zbiorczy e-mail [A+B] dla jednoczesnych sygnałów A-INTRADAY i B-SWING."""
        if not market_profile.signals_enabled:
            return False
        dedup_key = f"open:{signal_a.symbol}:A+B:{signal_a.signal}:{signal_a.time}"
        if not self._reserve_send_slot(dedup_key):
            return False

        msg = self.format_combined_signal_email(
            signal_a=signal_a,
            signal_b=signal_b,
            market_profile=market_profile,
            htf_bias=htf_bias,
            timeframe=timeframe,
        )
        try:
            await asyncio.to_thread(self._send_message_sync, msg)
            self._commit_send(
                dedup_key,
                kind="open_ab",
                symbol=signal_a.symbol,
                profile_id="A+B",
            )
            logger.info(
                "Wysłano zbiorczy alert e-mail [A+B]: %s %s (%s)",
                signal_a.symbol,
                signal_a.signal,
                timeframe,
            )
            return True
        except Exception as exc:
            self._rollback_send_slot(dedup_key)
            safe_err = self._mask_secret(str(exc))
            logger.warning(
                "Błąd wysyłki zbiorczego alertu e-mail dla %s (%s): %s",
                signal_a.symbol,
                type(exc).__name__,
                safe_err,
            )
            return False

    async def notify_signal_batch(
        self,
        items: Sequence[tuple[SignalLogEntry, MarketProfile, str | None, TimeframeType]],
    ) -> int:
        """Grupuje sygnały z tej samej świecy; dla jednoczesnych A-INTRADAY i B-SWING wysyła jeden mail [A+B]."""
        grouped: dict[
            tuple[str, str, int, TimeframeType],
            list[tuple[SignalLogEntry, MarketProfile, str | None, TimeframeType]],
        ] = {}
        for item in items:
            sig, prof, htf_bias, tf = item
            if not prof.signals_enabled:
                continue
            key = (sig.symbol, sig.signal, sig.time, tf)
            grouped.setdefault(key, []).append(item)

        sent_count = 0
        for (_, _, _, tf), group in grouped.items():
            by_pid = {
                (sig.profile_id or prof.profile_id): (sig, prof, htf_bias)
                for sig, prof, htf_bias, _ in group
            }
            if "A-INTRADAY" in by_pid and "B-SWING" in by_pid:
                sig_a, prof_a, htf_a = by_pid["A-INTRADAY"]
                sig_b, _, _ = by_pid["B-SWING"]
                if await self.notify_combined_signals(sig_a, sig_b, prof_a, htf_a, tf):
                    sent_count += 1
                for sig, prof, htf_bias, _ in group:
                    pid = sig.profile_id or prof.profile_id
                    if pid not in ("A-INTRADAY", "B-SWING"):
                        if await self.notify_signal(sig, prof, htf_bias, tf):
                            sent_count += 1
            else:
                for sig, prof, htf_bias, _ in group:
                    if await self.notify_signal(sig, prof, htf_bias, tf):
                        sent_count += 1
        return sent_count

    async def notify_close(
        self,
        signal_entry: SignalLogEntry,
        market_profile: MarketProfile,
        timeframe: TimeframeType,
        *,
        is_gap_recovery: bool = False,
    ) -> bool:
        """Wysyła statusowy e-mail o zamknięciu pozycji (WIN/LOSS/BE/EOD_CLOSE)."""
        if not self._settings.notify_close:
            return False
        if not market_profile.signals_enabled:
            return False
        if signal_entry.outcome not in ("WIN", "LOSS", "BE", "EOD_CLOSE"):
            return False

        profile_key = signal_entry.profile_id or market_profile.profile_id or "DEFAULT"
        dedup_key = f"close:{signal_entry.symbol}:{profile_key}:{signal_entry.time}"
        if not self._reserve_send_slot(dedup_key):
            return False

        msg = self.format_close_email(
            signal_entry=signal_entry,
            market_profile=market_profile,
            timeframe=timeframe,
            is_gap_recovery=is_gap_recovery,
        )
        try:
            await asyncio.to_thread(self._send_message_sync, msg)
            self._commit_send(
                dedup_key,
                kind="close",
                symbol=signal_entry.symbol,
                profile_id=profile_key,
            )
            logger.info(
                "Wysłano mail statusowy [%s]: %s [%s] %s -> %s (%+.2fR)",
                "UPDATE - NOC" if is_gap_recovery else "UPDATE",
                signal_entry.symbol,
                profile_key,
                signal_entry.signal,
                signal_entry.outcome,
                signal_entry.pnl_r or 0.0,
            )
            return True
        except Exception as exc:
            self._rollback_send_slot(dedup_key)
            safe_err = self._mask_secret(str(exc))
            logger.warning(
                "Błąd wysyłki e-maila zamknięcia dla %s (%s): %s",
                signal_entry.symbol,
                type(exc).__name__,
                safe_err,
            )
            return False

    async def send_test_email(self) -> None:
        """Wysyła e-mail testowy z 15-sekundowym cooldownem."""
        if not self._settings.enabled:
            raise EmailNotConfiguredError(
                "Alerty e-mail są wyłączone (EMAIL_ALERTS_ENABLED=false)"
            )
        if not self._settings.is_configured:
            raise EmailNotConfiguredError(
                "Brak pełnej konfiguracji SMTP (SMTP_USER, SMTP_APP_PASSWORD, SMTP_PORT)"
            )

        now_mono = self._monotonic()
        if (
            self._last_test_monotonic is not None
            and (now_mono - self._last_test_monotonic) < TEST_COOLDOWN_SECONDS
        ):
            remaining = max(
                1,
                int(TEST_COOLDOWN_SECONDS - (now_mono - self._last_test_monotonic) + 0.999),
            )
            raise EmailCooldownError(
                f"Odczekaj {remaining}s przed kolejnym testem e-mail"
            )

        self._last_test_monotonic = now_mono
        subject = "[GABTRADE] TEST — konfiguracja alertow OK"
        warsaw_tz = resolve_timezone("Europe/Warsaw")
        now_str = datetime.now(tz=warsaw_tz).strftime("%Y-%m-%d %H:%M:%S %Z")
        plain_body = "\n".join(
            [
                "GabTrade — Test powiadomień e-mail zakończony pomyślnie.",
                f"Host SMTP: {self._settings.smtp_host}:{self._settings.smtp_port}",
                f"Nadawca:   {self._settings.smtp_user}",
                f"Odbiorca:  {self._settings.recipient}",
                f"Czas:      {now_str}",
            ]
        )
        html_body = (
            f"<html><body style='font-family:Arial,sans-serif;background:#0f172a;color:#e2e8f0;padding:16px;'>"
            f"<div style='max-width:480px;margin:0 auto;background:#1e293b;border-radius:8px;padding:16px;border:1px solid #334155;'>"
            f"<h3 style='margin:0 0 8px;color:#4ade80;'>GabTrade — TEST OK</h3>"
            f"<p style='margin:0 0 6px;font-size:13px;'>Konfiguracja SMTP działa poprawnie ({html.escape(self._settings.smtp_host)}:{self._settings.smtp_port}).</p>"
            f"<p style='margin:0;font-size:12px;color:#94a3b8;'>Odbiorca: {html.escape(self._settings.recipient)} · {html.escape(now_str)}</p>"
            f"</div></body></html>"
        )
        msg = self._build_base_message(subject, plain_body, html_body)

        try:
            await asyncio.to_thread(self._send_message_sync, msg)
        except Exception as exc:
            safe_err = self._mask_secret(str(exc))
            logger.warning(
                "Błąd wysyłki testowego e-maila (%s): %s",
                type(exc).__name__,
                safe_err,
            )
            raise EmailSendError(f"Błąd wysyłki SMTP ({type(exc).__name__})") from exc
