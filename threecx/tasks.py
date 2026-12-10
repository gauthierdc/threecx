"""Synchronisation périodique du journal d'appels 3CX (API de configuration XAPI, V20 Enterprise)."""

import datetime
import re
import unicodedata
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import get_datetime, get_system_timezone, now_datetime

from threecx.threecx.call_logs import Call, parse_duration, upsert_call, utc_to_local
from threecx.threecx.client import ThreeCXClient

# Les transcriptions et résumés sont calculés par 3CX après l'appel : on relit une fenêtre
# déjà synchronisée pour les récupérer (les journaux existants sont seulement complétés).
OVERLAP = datetime.timedelta(hours=2)

# Titre stable du Journal des erreurs : c'est celui à ouvrir en production.
SKIP_SAMPLE_TITLE = "Synchro 3CX : échantillon de lignes ignorées"
ERROR_ROW_TITLE = "Synchro 3CX : ligne en erreur"

# Motifs d'ignorance, dans l'ordre d'affichage. « subrow » et « internal » sont normaux ;
# les trois autres indiquent que des appels externes n'ont pas été compris.
SKIP_REASONS = ("subrow", "internal", "direction", "no_number", "no_start")
ROUTINE_SKIP_REASONS = frozenset({"subrow", "internal"})

# SourceType / DestinationType sont des entiers (Pbx.CallLogData), pas des libellés traduits.
# Codes relevés sur le rapport d'appels et sur CallHistoryView : 0 extension, 1 tronc ou
# numéro externe, 4 file, 5 messagerie, 6 IVR, 7 fax, 8 parking, 12/13 numéro injoignable
# ou bloqué, 16 groupe. Le schéma OpenAPI ne documente pas ces valeurs.
EXTERNAL_DN_TYPES = frozenset({1, 12, 13})
EXTENSION_DN_TYPE = 0
QUEUE_DN_TYPES = frozenset({4, 16})

# Direction est une chaîne libre, souvent dans la langue du PBX (« Entrant », « Sortant »,
# « Incoming »…) et parfois vide. On ne se fie pas au seul sous-texte anglais inbound/outbound.
INBOUND_MARKERS = ("inbound", "incoming", "entrant", "entrante", "entree", "eingehend", "eingehende")
OUTBOUND_MARKERS = ("outbound", "outgoing", "sortant", "sortante", "sortie", "ausgehend", "ausgehende")
INTERNAL_MARKERS = ("internal", "interne", "intern", "local")

MIN_PHONE_DIGITS = 6
SAMPLE_SIZE = 3
# Ces textes sont longs et n'aident pas à comprendre pourquoi une ligne a été écartée.
SAMPLE_REDACTED = frozenset({"Transcription", "Summary"})


def sync_call_history(manual: bool = False, ignore_last_sync: bool = False) -> dict:
	settings = frappe.get_cached_doc("ThreeCX Settings")
	if not manual and not (settings.enabled and settings.xapi_sync_enabled):
		return {}

	ignore_last_sync = _as_bool(ignore_last_sync)
	period_to = datetime.datetime.now(datetime.timezone.utc)
	last_sync_utc = None
	if settings.last_sync:
		local = get_datetime(settings.last_sync).replace(tzinfo=ZoneInfo(get_system_timezone()))
		last_sync_utc = local.astimezone(datetime.timezone.utc)
	period_from = period_start(period_to, last_sync_utc, settings.sync_lookback_hours, ignore_last_sync)

	stats = {
		"rows": 0,
		"synced": 0,
		"skipped": 0,
		"errors": 0,
		"skipped_reasons": {},
		"period_from": _utc_stamp(period_from),
		"period_to": _utc_stamp(period_to),
		"ignore_last_sync": ignore_last_sync,
		"diagnostic_logged": False,
		"diagnostic_title": None,
	}
	rows = ThreeCXClient().call_log(period_from, period_to)
	stats["rows"] = len(rows)
	reason_counts: dict[str, int] = {}
	unexpected_samples: list[tuple[str, dict]] = []
	routine_samples: list[tuple[str, dict]] = []

	# classify_xapi_rows renvoie (appel, motif) : le zip donne (ligne, (appel, motif)).
	for row, (call, reason) in zip(rows, classify_xapi_rows(rows), strict=True):
		if not call:
			stats["skipped"] += 1
			reason_counts[reason] = reason_counts.get(reason, 0) + 1
			bucket = routine_samples if reason in ROUTINE_SKIP_REASONS else unexpected_samples
			if len(bucket) < SAMPLE_SIZE:
				bucket.append((reason, row if isinstance(row, dict) else {"value": row}))
			continue
		try:
			upsert_call(call)
			stats["synced"] += 1
			frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			stats["errors"] += 1
			frappe.log_error(
				title=ERROR_ROW_TITLE,
				message=f"{frappe.get_traceback()}\n{frappe.as_json(_sample_row(row), indent=2)}"[:12000],
			)

	stats["skipped_reasons"] = {key: reason_counts[key] for key in SKIP_REASONS if reason_counts.get(key)}
	# La cron ne doit pas remplir le Journal des erreurs avec les appels internes habituels.
	# On journalise un échantillon à la demande, ou quand aucune ligne n'a été importée
	# pour un motif inattendu (direction, numéro, heure) — le symptôme « tout est ignoré ».
	log_samples = list(unexpected_samples)
	if manual:
		log_samples += routine_samples[: SAMPLE_SIZE - len(log_samples)]
	fully_unexplained = stats["rows"] > 0 and stats["synced"] == 0 and bool(unexpected_samples)
	if log_samples and (manual or fully_unexplained):
		_log_skip_sample(log_samples[:SAMPLE_SIZE], stats)
		stats["diagnostic_logged"] = True
		stats["diagnostic_title"] = SKIP_SAMPLE_TITLE

	frappe.db.set_single_value("ThreeCX Settings", "last_sync", now_datetime())
	frappe.db.commit()
	return stats


def period_start(
	now_utc: datetime.datetime,
	last_sync_utc: datetime.datetime | None,
	lookback_hours: int | None,
	ignore_last_sync: bool,
) -> datetime.datetime:
	"""Début de fenêtre UTC. La synchro manuelle peut ignorer last_sync et rejouer le lookback."""
	if last_sync_utc is not None and not ignore_last_sync:
		return last_sync_utc - OVERLAP
	return now_utc - datetime.timedelta(hours=lookback_hours or 24)


def call_from_xapi(row: dict) -> Call | None:
	"""Ligne du rapport XAPI « Pbx.CallLogData » -> appel, ou None si elle ne fait pas un journal.

	Une ligne seule est l'appel principal, même quand Indent est supérieur à 0 (observé sur
	3CX V20 Update 6 et suivants). Un sous-segment n'est écarté que si une autre ligne du
	même MainCallHistoryId porte déjà l'appel.
	"""
	call, _reason = classify_xapi_rows([row])[0]
	return call


def classify_xapi_rows(rows: list) -> list[tuple[Call | None, str | None]]:
	"""Pour chaque ligne : l'appel à écrire (une fois par appel) ou un motif d'ignorance.

	Les segments qui partagent MainCallHistoryId ne produisent qu'un journal. L'enregistrement
	est pris sur le segment qui le porte (souvent le poste, pas la ligne du tronc).
	"""
	results: list[tuple[Call | None, str | None]] = [(None, "direction")] * len(rows)
	groups: dict[str, list[int]] = {}
	order: list[str] = []
	for index, row in enumerate(rows):
		if not isinstance(row, dict):
			continue
		key = _group_key(row, index)
		if key not in groups:
			groups[key] = []
			order.append(key)
		groups[key].append(index)

	for key in order:
		indexes = groups[key]
		segments = [rows[index] for index in indexes]
		call, reason, representative = _call_from_segments(segments)
		for offset, index in enumerate(indexes):
			if reason == "internal":
				results[index] = (None, "internal")
			elif offset == representative:
				results[index] = (call, None if call else reason)
			else:
				results[index] = (None, "subrow")
	return results


def _call_from_segments(segments: list[dict]) -> tuple[Call | None, str | None, int]:
	directions = [_segment_direction(row) for row in segments]
	external = [index for index, direction in enumerate(directions) if direction in ("inbound", "outbound")]
	if not external:
		if directions and all(direction == "internal" for direction in directions):
			return None, "internal", 0
		return None, "direction", 0

	representative = min(external, key=lambda index: _segment_rank(segments[index], index))
	direction = directions[representative]
	number = _number_for(segments, directions, representative, direction)
	if not number:
		return None, "no_number", representative

	start = None
	for row in segments:
		candidate = _start(row)
		if candidate and (start is None or candidate < start):
			start = candidate
	if not start:
		return None, "no_start", representative

	# Un appel distribué par une file n'est manqué que si aucun segment n'a été décroché.
	answered = any(_answered(row) is True for row in segments)
	call_type = (
		("Inbound" if answered else "Missed")
		if direction == "inbound"
		else ("Outbound" if answered else "Notanswered")
	)
	agent, agent_row = _pick_agent(segments, direction)
	recording_row, recording_id = _best_recording(segments)
	text_rows = [row for row in (recording_row, segments[representative], *segments) if row]
	main_id = next((row.get("MainCallHistoryId") for row in segments if row.get("MainCallHistoryId")), None)
	shell = segments[representative]

	return (
		Call(
			external_number=number,
			threecx_call_type=call_type,
			start=start,
			duration=max((parse_duration(row.get("TalkingDuration")) for row in segments), default=0),
			agent=agent,
			agent_name=_party_name(agent_row, "destination" if direction == "inbound" else "source"),
			queue=_queue(segments),
			contact_name=_party_name(shell, "source" if direction == "inbound" else "destination"),
			transcription=_first_value(text_rows, "Transcription"),
			summary=_first_value(text_rows, "Summary"),
			sentiment=_first_value(text_rows, "SentimentScore"),
			recording_url=_first_value(text_rows, "RecordingUrl"),
			recording_id=recording_id,
			cdr_id=main_id or shell.get("CallHistoryId") or shell.get("CdrId"),
			source="XAPI",
		),
		None,
		representative,
	)


def _segment_rank(row: dict, index: int) -> tuple:
	start = _start(row)
	return (_indent(row), start is None, start or datetime.datetime.max, index)


def _number_for(
	segments: list[dict], directions: list[str | None], representative: int, direction: str
) -> str | None:
	ordered = sorted(
		(index for index, candidate in enumerate(directions) if candidate == direction),
		key=lambda index: (index != representative, _indent(segments[index]), index),
	)
	for index in ordered:
		if number := _external_number(segments[index], direction):
			return number
	for index, candidate in enumerate(directions):
		if candidate in ("inbound", "outbound") and (number := _external_number(segments[index], candidate)):
			return number
	return None


def _segment_direction(row: dict) -> str | None:
	"""Direction d'un segment : texte (toutes langues) puis types de postes, puis les numéros."""
	text = _direction_from_text(row.get("Direction"), row.get("CallType"))
	inferred = _direction_from_types(row)
	if text in ("inbound", "outbound"):
		return text
	if inferred in ("inbound", "outbound"):
		return inferred
	if text == "internal" or inferred == "internal":
		return "internal"
	return _direction_from_numbers(row)


def _direction_from_text(*values) -> str | None:
	text = " ".join(_fold(value) for value in values if value not in (None, ""))
	if not text:
		return None
	if _has_marker(text, INBOUND_MARKERS):
		return "inbound"
	if _has_marker(text, OUTBOUND_MARKERS):
		return "outbound"
	if _has_marker(text, INTERNAL_MARKERS):
		return "internal"
	return None


def _direction_from_types(row: dict) -> str | None:
	source = _dn_type(row.get("SourceType"))
	destination = _dn_type(row.get("DestinationType"))
	if source is None and destination is None:
		return None
	source_external = source in EXTERNAL_DN_TYPES
	destination_external = destination in EXTERNAL_DN_TYPES
	if source_external and not destination_external:
		return "inbound"
	if destination_external and not source_external:
		return "outbound"
	# Les deux bouts externes : transfert vers l'extérieur d'un appel déjà entrant.
	if source_external and destination_external:
		return "inbound"
	return "internal"


def _direction_from_numbers(row: dict) -> str | None:
	"""Dernier recours quand Direction est vide et que les types de postes manquent."""
	source_phone = _phone(row.get("SourceCallerId"))
	destination_phone = _phone(row.get("DestinationCallerId"))
	source_extension = _looks_like_extension(row.get("SourceDn"))
	destination_extension = _looks_like_extension(row.get("DestinationDn"))
	if source_phone and not destination_phone and (destination_extension or row.get("DestinationDn")):
		return "inbound"
	if destination_phone and not source_phone and (source_extension or row.get("SourceDn")):
		return "outbound"
	return None


def _external_number(row: dict, direction: str) -> str | None:
	if direction == "inbound":
		candidates = (row.get("SourceCallerId"), row.get("SourceDn"), row.get("ActionDnCallerId"))
	else:
		candidates = (row.get("DestinationCallerId"), row.get("DestinationDn"), row.get("ActionDnCallerId"))
	for candidate in candidates:
		if number := _phone(candidate):
			return number
	return None


def _phone(value) -> str | None:
	"""Numéro externe exploitable, ou None pour un poste, un libellé ou une chaîne vide."""
	if value is None:
		return None
	text = str(value).strip()
	if not text or re.fullmatch(r"(?i)(?:ext(?:ension)?\.?|poste)\s*\d{1,6}", text):
		return None
	if len(_digits(text)) < MIN_PHONE_DIGITS:
		return None
	if re.fullmatch(r"\+?[\d\s().-]+", text):
		return text
	match = re.search(r"\+?\d[\d\s().-]{4,}\d", text)
	if match and len(_digits(match.group(0))) >= MIN_PHONE_DIGITS:
		return match.group(0).strip()
	return None


def _pick_agent(segments: list[dict], direction: str) -> tuple[str | None, dict | None]:
	side = "destination" if direction == "inbound" else "source"
	candidates = []
	for index, row in enumerate(segments):
		extension = _extension_dn(row, side)
		if not extension:
			continue
		candidates.append(
			(
				_answered(row) is not True,
				_recording_id(row) is None,
				_indent(row),
				index,
				extension,
				row,
			)
		)
	if not candidates:
		return None, None
	best = min(candidates)
	return _normalize_extension(best[4]), best[5]


def _extension_dn(row: dict, side: str) -> str | None:
	type_key = "SourceType" if side == "source" else "DestinationType"
	dn_key = "SourceDn" if side == "source" else "DestinationDn"
	dn_type = _dn_type(row.get(type_key))
	dn = row.get(dn_key)
	if dn in (None, ""):
		return None
	if dn_type == EXTENSION_DN_TYPE or (dn_type is None and _looks_like_extension(dn)):
		return str(dn).strip()
	return None


def _looks_like_extension(value) -> bool:
	text = str(value or "").strip()
	if not text:
		return False
	if re.fullmatch(r"(?i)(?:ext(?:ension)?\.?|poste)\s*\d{1,6}", text):
		return True
	return bool(re.fullmatch(r"\d{2,5}", text))


def _normalize_extension(value: str) -> str:
	match = re.fullmatch(r"(?i)(?:ext(?:ension)?\.?|poste)\s*(\d{1,6})", value.strip())
	return match.group(1) if match else value.strip()


def _queue(segments: list[dict]) -> str | None:
	for row in segments:
		if _dn_type(row.get("DestinationType")) not in QUEUE_DN_TYPES:
			continue
		if row.get("DestinationDn") not in (None, ""):
			return str(row.get("DestinationDn")).strip()
	return None


def _party_name(row: dict | None, side: str) -> str | None:
	if not row:
		return None
	key = "SourceDisplayName" if side == "source" else "DestinationDisplayName"
	value = row.get(key)
	text = str(value).strip() if value not in (None, "") else ""
	return text or None


def _best_recording(segments: list[dict]) -> tuple[dict | None, int | None]:
	ranked = []
	for index, row in enumerate(segments):
		recording_id = _recording_id(row)
		if not recording_id and not row.get("RecordingUrl"):
			continue
		on_extension = bool(_extension_dn(row, "destination") or _extension_dn(row, "source"))
		rank = (
			0 if recording_id and on_extension and _answered(row) is True else 1 if recording_id else 2,
			_indent(row),
			index,
		)
		ranked.append((rank, row, recording_id))
	if not ranked:
		return None, None
	best = min(ranked)
	return best[1], best[2]


def _recording_id(row: dict) -> int | None:
	for recording in _recordings(row):
		if (recording_id := _positive_int(recording.get("Id"))) is not None:
			return recording_id
	for key in ("DstRecId", "SrcRecId"):
		if (recording_id := _positive_int(row.get(key))) is not None:
			return recording_id
	return None


def _recordings(row: dict) -> list[dict]:
	value = row.get("Recordings")
	if isinstance(value, dict):
		value = value.get("value") or value.get("results") or [value]
	if not isinstance(value, list):
		return []
	return [item for item in value if isinstance(item, dict)]


def _first_value(rows: list[dict], key: str):
	seen = set()
	for row in rows:
		if id(row) in seen:
			continue
		seen.add(id(row))
		if row.get(key) not in (None, ""):
			return row.get(key)
		for recording in _recordings(row):
			if recording.get(key) not in (None, ""):
				return recording.get(key)
	return None


def _answered(row: dict) -> bool | None:
	value = row.get("Answered")
	if isinstance(value, bool):
		return value
	if isinstance(value, int | float) and value in (0, 1) and not isinstance(value, bool):
		return bool(value)
	if isinstance(value, str):
		folded = _fold(value)
		if folded in {"true", "1", "yes", "oui"}:
			return True
		if folded in {"false", "0", "no", "non"}:
			return False
	status = _fold(row.get("Status"))
	if not status:
		return None
	# « non répondu » contient « répondu » : les formes négatives passent en premier.
	if any(
		marker in status
		for marker in (
			"unanswered",
			"not answered",
			"no answer",
			"missed",
			"sans reponse",
			"non repondu",
			"non-repondu",
		)
	):
		return False
	if any(marker in status for marker in ("answered", "repondu")):
		return True
	return None


def _start(row: dict) -> datetime.datetime | None:
	try:
		return utc_to_local(row.get("StartTime"))
	except (TypeError, ValueError, OverflowError):
		return None


def _group_key(row: dict, index: int) -> str:
	for key in ("MainCallHistoryId", "CallHistoryId", "CdrId"):
		if row.get(key) not in (None, ""):
			return f"{key}:{row.get(key)}"
	return f"row:{index}"


def _indent(row: dict) -> int:
	parsed = _dn_type(row.get("Indent"))
	return parsed if parsed is not None and parsed >= 0 else 0


def _dn_type(value) -> int | None:
	if value in (None, ""):
		return None
	try:
		return int(value)
	except (TypeError, ValueError):
		try:
			return int(float(value))
		except (TypeError, ValueError):
			return None


def _positive_int(value) -> int | None:
	parsed = _dn_type(value)
	if parsed is not None and parsed > 0:
		return parsed
	return None


def _digits(value) -> str:
	return re.sub(r"\D", "", str(value or ""))


def _fold(value) -> str:
	text = str(value).strip().casefold()
	decomposed = unicodedata.normalize("NFKD", text)
	return "".join(char for char in decomposed if not unicodedata.combining(char))


def _has_marker(text: str, markers: tuple[str, ...]) -> bool:
	return any(re.search(rf"(?<![a-z]){re.escape(marker)}(?![a-z])", text) for marker in markers)


def _as_bool(value) -> bool:
	if isinstance(value, bool):
		return value
	return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _utc_stamp(value: datetime.datetime) -> str:
	if value.tzinfo:
		value = value.astimezone(datetime.timezone.utc)
	return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _log_skip_sample(samples: list[tuple[str, dict]], stats: dict):
	payload = {
		"rows": stats["rows"],
		"synced": stats["synced"],
		"skipped": stats["skipped"],
		"errors": stats["errors"],
		"skipped_reasons": stats["skipped_reasons"],
		"period_from": stats["period_from"],
		"period_to": stats["period_to"],
		"ignore_last_sync": stats["ignore_last_sync"],
		"sample": [{"reason": reason, "row": _sample_row(row)} for reason, row in samples],
	}
	frappe.log_error(title=SKIP_SAMPLE_TITLE, message=frappe.as_json(payload, indent=2)[:12000])


def _sample_row(row: dict) -> dict:
	"""Ligne brute tronquée : on garde les noms de champs inattendus, pas les transcriptions."""
	if not isinstance(row, dict):
		return {"value": str(row)[:160]}
	sample = {}
	for key, value in row.items():
		if str(key).startswith("@"):
			continue
		if key in SAMPLE_REDACTED:
			if value not in (None, ""):
				sample[key] = f"<{len(str(value))} caractères>"
			continue
		if key == "Recordings":
			sample["Recordings"] = [{"Id": recording.get("Id")} for recording in _recordings(row)[:3]]
			continue
		sample[key] = _truncate(value)
	return sample


def _truncate(value):
	if isinstance(value, str) and len(value) > 160:
		return value[:160] + "…"
	if isinstance(value, dict):
		return {key: _truncate(item) for key, item in list(value.items())[:30]}
	if isinstance(value, list):
		return [_truncate(item) for item in value[:5]]
	return value
