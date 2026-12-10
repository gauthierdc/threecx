// Copyright (c) 2026, Verre & Transparence and contributors
// For license information, please see license.txt

const SKIP_REASON_LABELS = {
	subrow: __("sous-segments"),
	internal: __("appels internes"),
	direction: __("direction inconnue"),
	no_number: __("numéro externe manquant"),
	no_start: __("heure de début manquante"),
};

function format_sync_result(message) {
	const reasons = Object.entries(message.skipped_reasons || {})
		.map(([code, count]) => `${SKIP_REASON_LABELS[code] || code} : ${count}`)
		.join(", ");
	let text = __(
		"{0} lignes lues dans 3CX : {1} appels synchronisés, {2} ignorées, {3} erreurs.",
		[message.rows, message.synced, message.skipped, message.errors]
	);
	if (message.period_from) {
		text += `<br>${__("Période UTC")} : ${frappe.utils.escape_html(message.period_from)} — ${frappe.utils.escape_html(message.period_to)}`;
	}
	if (reasons) {
		text += `<br>${__("Ignorées")} : ${reasons}`;
	}
	if (message.diagnostic_logged && message.diagnostic_title) {
		text += `<br>${__(
			"Un échantillon des lignes ignorées est dans le Journal des erreurs, titre « {0} ».",
			[message.diagnostic_title]
		)}`;
	}
	return text;
}

frappe.ui.form.on("ThreeCX Settings", {
	refresh(frm) {
		frm.add_custom_button(__("Télécharger le template 3CX"), () => {
			if (frm.is_dirty()) {
				return frappe.msgprint(__("Enregistrez les paramètres avant de générer le template."));
			}
			window.open("/api/method/threecx.api.desk.download_template");
		});

		frm.add_custom_button(
			__("Tester la connexion API"),
			() =>
				frm.call({ method: "threecx.api.desk.test_connection", freeze: true }).then(({ message }) => {
					const rows = Object.entries(message)
						.map(
							([key, value]) =>
								`<tr><td>${key}</td><td>${frappe.utils.escape_html(String(value ?? ""))}</td></tr>`
						)
						.join("");
					frappe.msgprint({
						title: __("Connexion à 3CX réussie"),
						indicator: "green",
						message: `<table class="table table-bordered">${rows}</table>`,
					});
				}),
			__("API 3CX")
		);

		frm.add_custom_button(
			__("Synchroniser l'historique maintenant"),
			() => {
				if (frm.is_dirty()) {
					return frappe.msgprint(__("Enregistrez les paramètres avant de synchroniser."));
				}
				const hours = frm.doc.sync_lookback_hours || 24;
				const dialog = new frappe.ui.Dialog({
					title: __("Synchroniser l'historique"),
					fields: [
						{
							fieldtype: "Check",
							fieldname: "ignore_last_sync",
							label: __("Ignorer la dernière synchronisation"),
							description: __(
								"Relit les {0} dernières heures au lieu de reprendre depuis la dernière synchronisation. À cocher une fois après une correction : les lignes ignorées ont quand même avancé cette date.",
								[hours]
							),
						},
					],
					primary_action_label: __("Synchroniser"),
					primary_action(values) {
						dialog.hide();
						frm.call({
							method: "threecx.api.desk.sync_now",
							args: { ignore_last_sync: values.ignore_last_sync ? 1 : 0 },
							freeze: true,
							freeze_message: __("Synchronisation avec 3CX…"),
						}).then(({ message }) => {
							frappe.msgprint({
								title: __("Synchronisation 3CX"),
								indicator: message.synced || !message.rows ? "green" : "orange",
								message: format_sync_result(message),
							});
							frm.reload_doc();
						});
					},
				});
				dialog.show();
			},
			__("API 3CX")
		);
	},
});
