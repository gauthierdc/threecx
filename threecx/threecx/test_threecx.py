import datetime
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from threecx.api import crm
from threecx.tasks import OVERLAP, call_from_xapi, classify_xapi_rows, period_start, sync_call_history
from threecx.threecx.call_logs import upsert_call, utc_to_local


class TestThreeCX(FrappeTestCase):
	def setUp(self):
		settings = frappe.get_single("ThreeCX Settings")
		settings.update(
			{
				"enabled": 1,
				"erp_url": "https://erp.test",
				"match_digits": 9,
				"lookup_contacts": 1,
				"lookup_leads": 1,
				"contact_url_target": "Contact",
				"log_calls": 1,
				"log_unmatched_calls": 0,
			}
		)
		settings.save()
		frappe.clear_document_cache("ThreeCX Settings", "ThreeCX Settings")

		self.contact = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": "Jeanne",
				"last_name": "Test3CX",
				"company_name": "Verrerie Test",
			}
		)
		self.contact.add_phone("06 12 34 56 78", is_primary_phone=1)
		self.contact.insert(ignore_permissions=True)

	def test_lookup_matches_international_format(self):
		result = crm.lookup("+33612345678", "Inbound")
		match = next(c for c in result["contacts"] if c["id"] == self.contact.name)
		self.assertEqual(match["phone"], "+33612345678")
		self.assertEqual(match["company"], "Verrerie Test")
		self.assertTrue(match["url"].startswith("https://erp.test/app/contact/"))

	def test_short_number_never_matches(self):
		self.assertEqual(crm.lookup("101")["contacts"], [])

	def test_report_call_then_xapi_sync_completes_same_log(self):
		crm.report_call(
			call_type="Inbound",
			number="+33612345678",
			entity_id=self.contact.name,
			entity_type="Contact",
			agent="101",
			duration="00:02:05",
			start_time="2026-11-14T09:00:00Z",
			summary="Demande de devis",
		)
		call = call_from_xapi(
			{
				"Direction": "Inbound",
				"Answered": True,
				"SourceCallerId": "0612345678",
				"DestinationDn": "101",
				"StartTime": "2026-11-14T09:00:20Z",
				"TalkingDuration": "PT2M5S",
				"Transcription": "Bonjour, je voudrais un devis.",
				"MainCallHistoryId": "test-3cx-1",
			}
		)
		log = upsert_call(call)

		logs = frappe.get_all("Call Log", filters={"from": ["like", "%612345678"], "name": ["like", "3cx-%"]})
		self.assertEqual(len(logs), 1)
		self.assertEqual(log.summary, "Demande de devis")
		self.assertEqual(log.threecx_transcription, "Bonjour, je voudrais un devis.")
		self.assertEqual(log.duration, 125)
		self.assertIn(
			("Contact", self.contact.name), [(link.link_doctype, link.link_name) for link in log.links]
		)

	def test_unmatched_call_not_logged_by_default(self):
		result = crm.report_call(call_type="Missed", number="+33100000000", start_time="2026-11-14T09:00:00Z")
		self.assertFalse(result["logged"])

	def test_internal_xapi_rows_are_skipped(self):
		self.assertIsNone(call_from_xapi({"Direction": "Internal", "StartTime": "2026-11-14T09:00:00Z"}))
		internal = {
			"Indent": 1,
			"SourceType": 0,
			"DestinationType": 0,
			"SourceDn": "101",
			"DestinationDn": "102",
			"StartTime": "2026-11-14T09:00:00Z",
			"MainCallHistoryId": "internal-1",
		}
		call, reason = classify_xapi_rows([internal])[0]
		self.assertIsNone(call)
		self.assertEqual(reason, "internal")

	def test_main_row_with_nonzero_indent_is_imported(self):
		"""Depuis 3CX V20 U6, la ligne principale arrive avec Indent 1 (plus 0)."""
		call = call_from_xapi(
			{
				"Indent": 1,
				"Direction": "Entrant",
				"Answered": True,
				"SourceCallerId": "0612345678",
				"DestinationDn": "101",
				"StartTime": "2026-11-14T09:00:20.4413917Z",
				"TalkingDuration": "PT1M",
				"MainCallHistoryId": "indent-1",
			}
		)
		self.assertEqual(call.threecx_call_type, "Inbound")
		self.assertEqual(call.external_number, "0612345678")
		self.assertEqual(call.agent, "101")
		self.assertEqual(call.duration, 60)
		self.assertEqual(call.cdr_id, "indent-1")

	def test_direction_words_and_dn_types(self):
		incoming = call_from_xapi(
			{
				"Direction": "Incoming",
				"Answered": False,
				"SourceCallerId": "« Dupont » <+33142000000>",
				"DestinationDn": "Ext.101",
				"StartTime": "2026-11-14T09:00:00Z",
			}
		)
		self.assertEqual(incoming.threecx_call_type, "Missed")
		self.assertEqual(incoming.external_number, "+33142000000")
		self.assertEqual(incoming.agent, "101")

		outbound = call_from_xapi(
			{
				"Direction": "Sortant",
				"CallType": "Outgoing",
				"Answered": True,
				"SourceType": "0",
				"SourceDn": "102",
				"SourceDisplayName": "Paul",
				"DestinationType": 1,
				"DestinationCallerId": "01 40 50 60 70",
				"StartTime": "2026-11-14T11:00:00Z",
				"Indent": "1",
			}
		)
		self.assertEqual(outbound.threecx_call_type, "Outbound")
		self.assertEqual(outbound.external_number, "01 40 50 60 70")
		self.assertEqual(outbound.agent, "102")
		self.assertEqual(outbound.agent_name, "Paul")

		inferred = call_from_xapi(
			{
				"Indent": 1,
				"Direction": "",
				"Answered": False,
				"SourceType": 1,
				"SourceCallerId": "0611111111",
				"DestinationType": 4,
				"DestinationDn": "800",
				"DestinationDisplayName": "Accueil",
				"StartTime": "2026-11-14T12:00:00Z",
				"MainCallHistoryId": "queue-missed",
			}
		)
		self.assertEqual(inferred.threecx_call_type, "Missed")
		self.assertEqual(inferred.queue, "800")
		self.assertIsNone(inferred.agent)

		self.assertIsNone(utc_to_local("0001-01-01T00:00:00.0000000+00:00"))
		call, reason = classify_xapi_rows(
			[
				{
					"Direction": "Inbound",
					"SourceCallerId": "0612345678",
					"DestinationDn": "101",
					"StartTime": "0001-01-01T00:00:00.0000000Z",
				}
			]
		)[0]
		self.assertIsNone(call)
		self.assertEqual(reason, "no_start")

	def test_segments_collapse_to_one_call_and_keep_the_recording(self):
		rows = [
			{
				"Indent": 1,
				"Direction": None,
				"Answered": False,
				"SourceType": 1,
				"SourceCallerId": "0612345678",
				"SourceDisplayName": "Jeanne Test3CX",
				"DestinationType": 4,
				"DestinationDn": "800",
				"StartTime": "2026-11-14T09:00:00Z",
				"TalkingDuration": "PT2M5S",
				"MainCallHistoryId": "main-rec",
				"CallHistoryId": "seg-trunk",
			},
			{
				"Indent": 2,
				"Direction": "Interne",
				"Answered": True,
				"SourceType": 4,
				"SourceDn": "800",
				"DestinationType": 0,
				"DestinationDn": "101",
				"DestinationDisplayName": "Accueil",
				"StartTime": "2026-11-14T09:00:12Z",
				"TalkingDuration": "PT1M50S",
				"MainCallHistoryId": "main-rec",
				"CallHistoryId": "seg-ext",
				"Recordings": [{"Id": 55, "Transcription": "Bonjour, je voudrais un devis."}],
				"DstRecId": 0,
			},
			{
				"Indent": 1,
				"Direction": "Outbound",
				"Answered": False,
				"SourceType": 0,
				"SourceDn": "101",
				"DestinationType": 1,
				"DestinationCallerId": "0140506070",
				"StartTime": "2026-11-14T10:00:00Z",
				"MainCallHistoryId": "other-call",
				"DstRecId": 77,
			},
		]
		classified = classify_xapi_rows(rows)
		self.assertEqual([reason for _call, reason in classified], [None, "subrow", None])
		trunk, _extension, other = (call for call, _reason in classified)
		self.assertEqual(trunk.threecx_call_type, "Inbound")
		self.assertEqual(trunk.external_number, "0612345678")
		self.assertEqual(trunk.agent, "101")
		self.assertEqual(trunk.agent_name, "Accueil")
		self.assertEqual(trunk.queue, "800")
		self.assertEqual(trunk.recording_id, 55)
		self.assertEqual(trunk.transcription, "Bonjour, je voudrais un devis.")
		self.assertEqual(trunk.cdr_id, "main-rec")
		self.assertEqual(trunk.duration, 125)
		self.assertEqual(other.recording_id, 77)
		self.assertEqual(other.threecx_call_type, "Notanswered")

		log = upsert_call(trunk)
		self.assertEqual(log.threecx_recording_id, 55)
		self.assertIn("threecx.api.desk.recording", log.recording_url)
		logs = frappe.get_all("Call Log", filters={"threecx_cdr_id": "main-rec"})
		self.assertEqual(len(logs), 1)

	def test_sync_call_history_imports_external_calls_and_counts_skips(self):
		"""Couvre la boucle de sync_call_history (zip ligne / (appel, motif))."""
		settings = frappe.get_single("ThreeCX Settings")
		settings.sync_lookback_hours = 48
		settings.last_sync = frappe.utils.now_datetime()
		settings.save()
		frappe.clear_document_cache("ThreeCX Settings", "ThreeCX Settings")

		rows = [
			{
				"Indent": 1,
				"Direction": "Entrant",
				"Answered": True,
				"SourceCallerId": "0612345678",
				"DestinationDn": "101",
				"StartTime": "2026-11-14T09:00:20Z",
				"TalkingDuration": "PT1M",
				"MainCallHistoryId": "sync-loop-1",
				"Recordings": [{"Id": 91}],
			},
			{
				"Indent": 2,
				"Direction": "Interne",
				"SourceType": 0,
				"SourceDn": "101",
				"DestinationType": 0,
				"DestinationDn": "102",
				"StartTime": "2026-11-14T09:00:25Z",
				"MainCallHistoryId": "sync-loop-1",
			},
			{
				"Indent": 1,
				"Direction": "Internal",
				"SourceType": 0,
				"DestinationType": 0,
				"SourceDn": "101",
				"DestinationDn": "103",
				"StartTime": "2026-11-14T09:30:00Z",
				"MainCallHistoryId": "sync-loop-internal",
			},
		]
		with (
			patch("threecx.tasks.ThreeCXClient") as client_cls,
			patch("frappe.db.commit"),
			patch("frappe.log_error") as log_error,
		):
			client_cls.return_value.call_log.return_value = rows
			stats = sync_call_history(manual=True, ignore_last_sync=1)

		period_from, period_to = client_cls.return_value.call_log.call_args.args
		self.assertAlmostEqual((period_to - period_from).total_seconds(), 48 * 3600, delta=120)
		self.assertEqual(stats["rows"], 3)
		self.assertEqual(stats["synced"], 1)
		self.assertEqual(stats["skipped"], 2)
		self.assertEqual(stats["errors"], 0)
		self.assertEqual(stats["skipped_reasons"], {"subrow": 1, "internal": 1})
		self.assertTrue(stats["ignore_last_sync"])
		self.assertTrue(stats["diagnostic_logged"])
		self.assertEqual(stats["diagnostic_title"], "Synchro 3CX : échantillon de lignes ignorées")
		log_error.assert_called_once()
		self.assertEqual(log_error.call_args.kwargs["title"], "Synchro 3CX : échantillon de lignes ignorées")

		logs = frappe.get_all(
			"Call Log",
			filters={"threecx_cdr_id": "sync-loop-1"},
			fields=["name", "threecx_recording_id", "threecx_call_type"],
		)
		self.assertEqual(len(logs), 1)
		self.assertEqual(logs[0].threecx_recording_id, 91)
		self.assertEqual(logs[0].threecx_call_type, "Inbound")
		self.assertFalse(frappe.db.exists("Call Log", {"threecx_cdr_id": "sync-loop-internal"}))

	def test_period_start_can_ignore_last_sync(self):
		now = datetime.datetime(2026, 12, 10, 15, 0, tzinfo=datetime.timezone.utc)
		last = now - datetime.timedelta(minutes=20)
		self.assertEqual(period_start(now, last, 24, False), last - OVERLAP)
		self.assertEqual(period_start(now, last, 24, True), now - datetime.timedelta(hours=24))
		self.assertEqual(period_start(now, None, 48, False), now - datetime.timedelta(hours=48))
		self.assertEqual(period_start(now, last, None, True), now - datetime.timedelta(hours=24))

	def test_lead_and_its_contact_are_one_match(self):
		lead = frappe.get_doc(
			{"doctype": "Lead", "first_name": "Paul", "last_name": "Test3CX", "phone": "+33 1 98 76 12 34"}
		).insert(ignore_permissions=True)
		contact = frappe.get_doc({"doctype": "Contact", "first_name": "Paul", "last_name": "Test3CX"})
		contact.add_phone("01 98 76 12 34")
		contact.append("links", {"link_doctype": "Lead", "link_name": lead.name})
		contact.insert(ignore_permissions=True)

		matches = crm.lookup("0198761234")["contacts"]
		self.assertEqual([(m["type"], m["id"]) for m in matches], [("Lead", lead.name)])
