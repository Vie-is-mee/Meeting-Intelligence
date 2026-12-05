"""Explicit-anchor Vietnamese/ISO temporal normalization.

Rules:
- Never calls datetime.now() or infers an unstated meeting date/year.
- Preserves raw expression, precision, relation (before/on/by/after/between),
  and explicit unresolved/ambiguous reasons.
- Uses zoneinfo.ZoneInfo for real timezone + DST arithmetic.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .contracts import (
    EvidenceSpan,
    TemporalRelation,
    TemporalValue,
)

_WEEKDAY_MAP: dict[str, int] = {
    "thứ hai": 0,
    "thứ 2": 0,
    "t2": 0,
    "monday": 0,
    "thứ ba": 1,
    "thứ 3": 1,
    "t3": 1,
    "tuesday": 1,
    "thứ tư": 2,
    "thứ 4": 2,
    "t4": 2,
    "wednesday": 2,
    "thứ năm": 3,
    "thứ 5": 3,
    "t5": 3,
    "thursday": 3,
    "thứ sáu": 4,
    "thứ 6": 4,
    "t6": 4,
    "friday": 4,
    "thứ bảy": 5,
    "thứ 7": 5,
    "t7": 5,
    "saturday": 5,
    "chủ nhật": 6,
    "cn": 6,
    "sunday": 6,
}

_EVENT_BOUND_RE = re.compile(
    r"(?i)\b(?:trước|sau|khi|ngay\s+sau|đến\s+khi)\s+"
    r"(?:lần|đợt|buổi|phiên|kỳ|cuộc\s+họp|bản\s+thử|release|demo|sprint|pháp\s+chế|kiểm\s+thử)\b"
)
_ISO_DATETIME_RE = re.compile(
    r"^(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})(?:[T ](?P<hh>\d{2}):(?P<mm>\d{2})(?::(?P<ss>\d{2}))?(?P<tz>Z|[+-]\d{2}:\d{2})?)?$"
)
_SLASH_FULL_RE = re.compile(r"^(?:ngày\s+)?(?P<a>\d{1,2})[/\-](?P<b>\d{1,2})[/\-](?P<y>\d{4})$")
_SLASH_SHORT_RE = re.compile(r"^(?:ngày\s+)?(?P<a>\d{1,2})[/\-](?P<b>\d{1,2})$")
_DAY_MONTH_VI_RE = re.compile(
    r"^ngày\s+(?P<d>\d{1,2})\s+tháng\s+(?P<m>\d{1,2})(?:\s+năm\s+(?P<y>\d{4}))?$"
)
_COARSE_TIME_RE = re.compile(
    r"(?i)^(?:eod|cuối\s+ngày|đầu\s+ngày|buổi\s+chiều|chiều|sáng|tối|trưa|\d{1,2}\s*(?:giờ|h)(?:\s*\d{1,2})?)$"
)
_CLOCK_TIME_RE = re.compile(r"^(?P<hh>\d{1,2})(?::(?P<mm>\d{2})|h(?P<mm2>\d{2})?|\s*giờ(?:\s*(?P<mm3>\d{1,2}))?)$")


def _extract_relation(text: str) -> tuple[TemporalRelation, str]:
    s = " ".join(unicodedata.normalize("NFC", text).strip().split())
    low = s.casefold()
    prefixes: list[tuple[str, TemporalRelation]] = [
        ("chậm nhất là ", "by"),
        ("chậm nhất ", "by"),
        ("muộn nhất là ", "by"),
        ("muộn nhất ", "by"),
        ("tối đa ", "by"),
        ("trước ngày ", "before"),
        ("trước ", "before"),
        ("before ", "before"),
        ("by ", "by"),
        ("sau ngày ", "after"),
        ("sau ", "after"),
        ("after ", "after"),
        ("vào ngày ", "on"),
        ("vào ", "on"),
    ]
    for pref, rel in prefixes:
        if low.startswith(pref):
            return rel, s[len(pref) :].strip()
    if low.startswith("từ ") and " đến " in low:
        return "between", s
    return "on", s


def _parse_anchor(anchor_iso: str | None, timezone_name: str | None) -> tuple[datetime | None, str | None, str | None]:
    """Return (localized_anchor_dt, resolved_tz_name, error_reason)."""
    if not anchor_iso:
        return None, timezone_name, "missing_meeting_anchor"
    tz_obj: ZoneInfo | None = None
    tz_label = timezone_name
    if timezone_name:
        try:
            tz_obj = ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError):
            return None, timezone_name, f"invalid_timezone:{timezone_name}"
    try:
        dt = datetime.fromisoformat(anchor_iso.replace("Z", "+00:00"))
    except ValueError:
        return None, tz_label, "invalid_anchor_iso"
    if dt.tzinfo is None:
        if tz_obj is None:
            return None, None, "anchor_missing_timezone"
        dt = dt.replace(tzinfo=tz_obj)
    elif tz_obj is not None:
        dt = dt.astimezone(tz_obj)
    else:
        tz_label = str(dt.tzinfo)
    return dt, tz_label, None


def cleared_temporal_value(span: EvidenceSpan | None = None) -> TemporalValue:
    return TemporalValue(
        raw=None,
        span=span,
        precision="unknown",
        relation="unknown",
        resolution_status="cleared",
        reason="explicitly_cleared",
    )


def normalize_temporal_value(
    raw: str | None,
    *,
    span: EvidenceSpan | None = None,
    anchor_iso: str | None = None,
    timezone_name: str | None = None,
    locale: str | None = "vi-VN",
) -> TemporalValue:
    """Deterministically normalize a raw due/time string strictly from explicit context."""
    if raw is None or not raw.strip():
        return TemporalValue(
            raw=raw,
            span=span,
            anchor=anchor_iso,
            timezone=timezone_name,
            precision="unknown",
            relation="unknown",
            resolution_status="not_applicable",
        )

    cleaned = " ".join(unicodedata.normalize("NFC", raw).strip().split())
    low_full = cleaned.casefold()

    # 1. Event-bound expressions (never produce a fake ISO calendar date)
    if _EVENT_BOUND_RE.search(low_full):
        rel, _ = _extract_relation(cleaned)
        return TemporalValue(
            raw=cleaned,
            span=span,
            anchor=anchor_iso,
            timezone=timezone_name,
            precision="event_bound",
            relation=rel,
            resolution_status="event_bound",
            reason="relative_to_event_not_calendar_date",
        )

    relation, body = _extract_relation(cleaned)
    body_low = body.casefold()
    anchor_dt, resolved_tz, anchor_err = _parse_anchor(anchor_iso, timezone_name)

    # 2. Explicit ISO date / datetime
    m_iso = _ISO_DATETIME_RE.match(body)
    if m_iso:
        y, mo, d = int(m_iso.group("y")), int(m_iso.group("m")), int(m_iso.group("d"))
        try:
            cal_date = date(y, mo, d)
        except ValueError:
            return TemporalValue(
                raw=cleaned,
                span=span,
                anchor=anchor_iso,
                timezone=resolved_tz,
                precision="date",
                relation=relation,
                resolution_status="invalid_date",
                reason="invalid_calendar_date",
            )
        if m_iso.group("hh") is None:
            return TemporalValue(
                raw=cleaned,
                span=span,
                anchor=anchor_iso,
                timezone=resolved_tz,
                precision="date",
                normalized_start=cal_date.isoformat(),
                normalized_end=cal_date.isoformat(),
                relation=relation,
                resolution_status="resolved",
            )
        hh, mm, ss = int(m_iso.group("hh")), int(m_iso.group("mm")), int(m_iso.group("ss") or "0")
        try:
            t_obj = time(hh, mm, ss)
        except ValueError:
            return TemporalValue(
                raw=cleaned,
                span=span,
                anchor=anchor_iso,
                timezone=resolved_tz,
                precision="datetime",
                relation=relation,
                resolution_status="invalid_date",
                reason="invalid_clock_time",
            )
        if m_iso.group("tz"):
            dt_val = datetime.fromisoformat(body.replace("Z", "+00:00"))
            return TemporalValue(
                raw=cleaned,
                span=span,
                anchor=anchor_iso,
                timezone=resolved_tz or str(dt_val.tzinfo),
                precision="datetime",
                normalized_start=dt_val.isoformat(),
                normalized_end=dt_val.isoformat(),
                relation=relation,
                resolution_status="resolved",
            )
        if resolved_tz:
            try:
                tz = ZoneInfo(resolved_tz)
                dt_val = datetime.combine(cal_date, t_obj, tzinfo=tz)
                return TemporalValue(
                    raw=cleaned,
                    span=span,
                    anchor=anchor_iso,
                    timezone=resolved_tz,
                    precision="datetime",
                    normalized_start=dt_val.isoformat(),
                    normalized_end=dt_val.isoformat(),
                    relation=relation,
                    resolution_status="resolved",
                )
            except (ZoneInfoNotFoundError, ValueError):
                pass
        return TemporalValue(
            raw=cleaned,
            span=span,
            anchor=anchor_iso,
            timezone=resolved_tz,
            precision="datetime",
            relation=relation,
            resolution_status="unresolved_anchor",
            reason="datetime_without_timezone",
        )

    # 3. Vietnamese "ngày D tháng M [năm Y]"
    m_vi_dm = _DAY_MONTH_VI_RE.match(body_low)
    if m_vi_dm:
        d, mo = int(m_vi_dm.group("d")), int(m_vi_dm.group("m"))
        y_str = m_vi_dm.group("y")
        if y_str is not None:
            y = int(y_str)
            try:
                cal = date(y, mo, d)
            except ValueError:
                return TemporalValue(
                    raw=cleaned,
                    span=span,
                    anchor=anchor_iso,
                    timezone=resolved_tz,
                    precision="date",
                    relation=relation,
                    resolution_status="invalid_date",
                    reason="invalid_calendar_date",
                )
            return TemporalValue(
                raw=cleaned,
                span=span,
                anchor=anchor_iso,
                timezone=resolved_tz,
                precision="date",
                normalized_start=cal.isoformat(),
                normalized_end=cal.isoformat(),
                relation=relation,
                resolution_status="resolved",
            )
        # Missing year -> check basic validity (using leap year 2024 so 29/02 isn't falsely called invalid)
        try:
            date(2024, mo, d)
        except ValueError:
            return TemporalValue(
                raw=cleaned,
                span=span,
                anchor=anchor_iso,
                timezone=resolved_tz,
                precision="date",
                relation=relation,
                resolution_status="invalid_date",
                reason="invalid_day_month",
            )
        alts: list[str] = []
        if anchor_dt is not None:
            for yr in (anchor_dt.year, anchor_dt.year + 1):
                try:
                    alts.append(date(yr, mo, d).isoformat())
                except ValueError:
                    pass
            return TemporalValue(
                raw=cleaned,
                span=span,
                anchor=anchor_iso,
                timezone=resolved_tz,
                precision="date",
                relation=relation,
                resolution_status="ambiguous",
                alternatives=alts,
                reason="missing_year_ambiguous",
            )
        return TemporalValue(
            raw=cleaned,
            span=span,
            anchor=anchor_iso,
            timezone=resolved_tz,
            precision="date",
            relation=relation,
            resolution_status="unresolved_anchor",
            reason="missing_year_and_anchor",
        )

    # 4. Slash dates DD/MM/YYYY or DD/MM (locale-gated)
    dmy_locale = bool(locale and locale.casefold().startswith(("vi", "en-gb", "fr", "de")))
    mdy_locale = bool(locale and locale.casefold().startswith("en-us"))

    m_sf = _SLASH_FULL_RE.match(body_low)
    if m_sf:
        a, b, y = int(m_sf.group("a")), int(m_sf.group("b")), int(m_sf.group("y"))
        if not dmy_locale and not mdy_locale:
            # Ambiguous when locale unknown and both <= 12 and unequal
            if 1 <= a <= 12 and 1 <= b <= 12 and a != b:
                alts = []
                for mo, da in ((b, a), (a, b)):
                    try:
                        alts.append(date(y, mo, da).isoformat())
                    except ValueError:
                        pass
                return TemporalValue(
                    raw=cleaned,
                    span=span,
                    anchor=anchor_iso,
                    timezone=resolved_tz,
                    precision="date",
                    relation=relation,
                    resolution_status="ambiguous",
                    alternatives=alts,
                    reason="slash_date_unknown_locale",
                )
        day_num, month_num = (b, a) if mdy_locale else (a, b)
        try:
            cal = date(y, month_num, day_num)
        except ValueError:
            return TemporalValue(
                raw=cleaned,
                span=span,
                anchor=anchor_iso,
                timezone=resolved_tz,
                precision="date",
                relation=relation,
                resolution_status="invalid_date",
                reason="invalid_calendar_date",
            )
        return TemporalValue(
            raw=cleaned,
            span=span,
            anchor=anchor_iso,
            timezone=resolved_tz,
            precision="date",
            normalized_start=cal.isoformat(),
            normalized_end=cal.isoformat(),
            relation=relation,
            resolution_status="resolved",
        )

    m_ss = _SLASH_SHORT_RE.match(body_low)
    if m_ss:
        a, b = int(m_ss.group("a")), int(m_ss.group("b"))
        if not dmy_locale and not mdy_locale:
            return TemporalValue(
                raw=cleaned,
                span=span,
                anchor=anchor_iso,
                timezone=resolved_tz,
                precision="date",
                relation=relation,
                resolution_status="ambiguous",
                reason="short_slash_date_unknown_locale",
            )
        day_num, month_num = (b, a) if mdy_locale else (a, b)
        try:
            date(2024, month_num, day_num)
        except ValueError:
            return TemporalValue(
                raw=cleaned,
                span=span,
                anchor=anchor_iso,
                timezone=resolved_tz,
                precision="date",
                relation=relation,
                resolution_status="invalid_date",
                reason="invalid_day_month",
            )
        if anchor_dt is None:
            return TemporalValue(
                raw=cleaned,
                span=span,
                anchor=anchor_iso,
                timezone=resolved_tz,
                precision="date",
                relation=relation,
                resolution_status="unresolved_anchor",
                reason="missing_year_and_anchor",
            )
        alts = []
        for yr in (anchor_dt.year, anchor_dt.year + 1):
            try:
                alts.append(date(yr, month_num, day_num).isoformat())
            except ValueError:
                pass
        return TemporalValue(
            raw=cleaned,
            span=span,
            anchor=anchor_iso,
            timezone=resolved_tz,
            precision="date",
            relation=relation,
            resolution_status="ambiguous",
            alternatives=alts,
            reason="missing_year_ambiguous",
        )

    # 5. Relative day expressions ("hôm nay", "ngày mai", "sáng mai", "ngày kia")
    if body_low in {"hôm nay", "today"}:
        if anchor_dt is None:
            return TemporalValue(
                raw=cleaned,
                span=span,
                anchor=anchor_iso,
                timezone=resolved_tz,
                precision="relative",
                relation=relation,
                resolution_status="unresolved_anchor",
                reason=anchor_err or "missing_meeting_anchor",
            )
        d_iso = anchor_dt.date().isoformat()
        return TemporalValue(
            raw=cleaned,
            span=span,
            anchor=anchor_iso,
            timezone=resolved_tz,
            precision="date",
            normalized_start=d_iso,
            normalized_end=d_iso,
            relation=relation,
            resolution_status="resolved",
        )

    if body_low in {"ngày mai", "mai", "sáng mai", "chiều mai", "tối mai", "tomorrow"}:
        if anchor_dt is None:
            return TemporalValue(
                raw=cleaned,
                span=span,
                anchor=anchor_iso,
                timezone=resolved_tz,
                precision="relative",
                relation=relation,
                resolution_status="unresolved_anchor",
                reason=anchor_err or "missing_meeting_anchor",
            )
        # Perform calendar-day addition in anchor local timezone (DST safe!).
        next_day = anchor_dt.date() + timedelta(days=1)
        coarse_note = (
            "part_of_day_coarse_date_only"
            if body_low in {"sáng mai", "chiều mai", "tối mai"}
            else None
        )
        return TemporalValue(
            raw=cleaned,
            span=span,
            anchor=anchor_iso,
            timezone=resolved_tz,
            precision="date",
            normalized_start=next_day.isoformat(),
            normalized_end=next_day.isoformat(),
            relation=relation,
            resolution_status="resolved",
            reason=coarse_note,
        )

    if body_low in {"ngày kia", "mốt", "ngày mốt"}:
        if anchor_dt is None:
            return TemporalValue(
                raw=cleaned,
                span=span,
                anchor=anchor_iso,
                timezone=resolved_tz,
                precision="relative",
                relation=relation,
                resolution_status="unresolved_anchor",
                reason=anchor_err or "missing_meeting_anchor",
            )
        target_day = anchor_dt.date() + timedelta(days=2)
        return TemporalValue(
            raw=cleaned,
            span=span,
            anchor=anchor_iso,
            timezone=resolved_tz,
            precision="date",
            normalized_start=target_day.isoformat(),
            normalized_end=target_day.isoformat(),
            relation=relation,
            resolution_status="resolved",
        )

    # 6. Week interval ("tuần sau" / "tuần tới" -> interval Mon..Sun, NEVER a single day)
    if body_low in {"tuần sau", "tuần tới", "next week"}:
        if anchor_dt is None:
            return TemporalValue(
                raw=cleaned,
                span=span,
                anchor=anchor_iso,
                timezone=resolved_tz,
                precision="range",
                relation=relation,
                resolution_status="unresolved_anchor",
                reason=anchor_err or "missing_meeting_anchor",
            )
        days_to_next_mon = 7 - anchor_dt.weekday()
        next_mon = anchor_dt.date() + timedelta(days=days_to_next_mon)
        next_sun = next_mon + timedelta(days=6)
        return TemporalValue(
            raw=cleaned,
            span=span,
            anchor=anchor_iso,
            timezone=resolved_tz,
            precision="range",
            normalized_start=next_mon.isoformat(),
            normalized_end=next_sun.isoformat(),
            relation=relation,
            resolution_status="resolved",
        )

    # 7. Weekday expressions ("thứ Sáu", "thứ Sáu tuần này", "thứ Sáu tuần sau")
    # Check optional week qualifier
    week_qual: str | None = None
    wk_body = body_low
    for part in ("sáng ", "chiều ", "tối ", "cuối "):
        if wk_body.startswith(part):
            wk_body = wk_body[len(part) :].strip()
    if wk_body.endswith(" tuần này"):
        week_qual = "this_week"
        wk_body = wk_body[: -len(" tuần này")].strip()
    elif wk_body.endswith(" tuần sau") or wk_body.endswith(" tuần tới"):
        week_qual = "next_week"
        wk_body = re.sub(r"\s+tuần\s+(?:sau|tới)$", "", wk_body).strip()

    if wk_body in _WEEKDAY_MAP:
        target_wd = _WEEKDAY_MAP[wk_body]
        if anchor_dt is None:
            return TemporalValue(
                raw=cleaned,
                span=span,
                anchor=anchor_iso,
                timezone=resolved_tz,
                precision="relative",
                relation=relation,
                resolution_status="unresolved_anchor",
                reason=anchor_err or "missing_meeting_anchor",
            )
        monday_this_week = anchor_dt.date() - timedelta(days=anchor_dt.weekday())
        if week_qual == "this_week":
            target = monday_this_week + timedelta(days=target_wd)
            return TemporalValue(
                raw=cleaned,
                span=span,
                anchor=anchor_iso,
                timezone=resolved_tz,
                precision="date",
                normalized_start=target.isoformat(),
                normalized_end=target.isoformat(),
                relation=relation,
                resolution_status="resolved",
            )
        if week_qual == "next_week":
            target = monday_this_week + timedelta(days=7 + target_wd)
            return TemporalValue(
                raw=cleaned,
                span=span,
                anchor=anchor_iso,
                timezone=resolved_tz,
                precision="date",
                normalized_start=target.isoformat(),
                normalized_end=target.isoformat(),
                relation=relation,
                resolution_status="resolved",
            )
        # Bare weekday ("thứ Sáu") without week qualifier -> ambiguous candidates!
        delta = (target_wd - anchor_dt.weekday()) % 7
        cand_1 = anchor_dt.date() + timedelta(days=delta if delta > 0 else 7)
        cand_2 = cand_1 + timedelta(days=7)
        return TemporalValue(
            raw=cleaned,
            span=span,
            anchor=anchor_iso,
            timezone=resolved_tz,
            precision="relative",
            relation=relation,
            resolution_status="ambiguous",
            alternatives=[cand_1.isoformat(), cand_2.isoformat()],
            reason="weekday_without_week_qualifier",
        )

    # 8. Coarse/time-only expressions ("EOD", "chiều", "trước 5 giờ") -> never invent exact datetime
    if _COARSE_TIME_RE.match(body_low) or _CLOCK_TIME_RE.match(body_low):
        return TemporalValue(
            raw=cleaned,
            span=span,
            anchor=anchor_iso,
            timezone=resolved_tz,
            precision="time",
            relation=relation,
            resolution_status="ambiguous" if anchor_dt is not None else "unresolved_anchor",
            reason="insufficient_exact_date_or_convention",
        )

    return TemporalValue(
        raw=cleaned,
        span=span,
        anchor=anchor_iso,
        timezone=resolved_tz,
        precision="unknown",
        relation=relation,
        resolution_status="unresolved_anchor" if anchor_dt is None else "ambiguous",
        reason="unrecognized_temporal_expression",
    )
