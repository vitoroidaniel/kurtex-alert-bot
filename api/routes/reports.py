"""Management reports, AI drafts, PDF delivery and CSV export."""
import csv, io, json, re
from flask import jsonify, request, session, Response
from backend.core.app_time import chicago_now
from backend.core.case_snapshot import DataUnavailable
from backend.domains.reporting import _clean_report_str, _pdf_esc, _build_deterministic_report_narrative


def register_report_routes(app, *, compute_report_data, load_cases, csv_cell,
                           ai_enabled, ai_call, logger):
    _compute_report_data = compute_report_data
    _cf_ai = ai_call

    @app.route("/api/report")
    def api_report():
        if not session.get("user"):
            return jsonify({"error": "unauthorized"}), 401
        try:
            data, err = _compute_report_data(
                request.args.get("period", "today"),
                request.args.get("from", ""),
                request.args.get("to", ""),
            )
            if err:
                return jsonify({"error": err[0]}), err[1]
            return jsonify(data)
        except DataUnavailable:
            raise
        except Exception as e:
            logger.error(f"api_report error: {e}")
            return jsonify({"error": "Unable to load data. Please retry."}), 500


    @app.route("/api/report/ai-draft", methods=["POST"])
    def api_report_ai_draft():
        if not session.get("user"):
            return jsonify({"error": "unauthorized"}), 401
        try:
            body = request.get_json(silent=True) or {}
            period = body.get("period", "today")
            date_from = body.get("from", "")
            date_to = body.get("to", "")
            tone = "detailed" if str(body.get("tone", "")).lower() == "detailed" else "executive"
            focus = _clean_report_str(body.get("focus", ""))[:180]
            raw_secs = body.get("sections") or ["summary", "agents", "groups", "vtype", "units", "missed"]
            selected = [s for s in raw_secs if s in ("summary", "agents", "groups", "vtype", "units", "missed")]

            data, err = _compute_report_data(period, date_from, date_to)
            if err:
                return jsonify({"error": err[0]}), err[1]

            fallback = _build_deterministic_report_narrative(data, selected, tone=tone, focus=focus)
            if not ai_enabled():
                return jsonify({"data": data, "narrative": fallback})

            compact_stats = {
                "period": data.get("label"),
                "total_cases": data.get("total"),
                "resolved": data.get("done"),
                "open": data.get("open"),
                "assigned": data.get("assigned"),
                "missed_sla": data.get("missed"),
                "resolution_rate_pct": data.get("rate"),
                "avg_response": data.get("avg_resp"),
                "top_agents": (data.get("leaderboard") or [])[:6],
                "top_groups": (data.get("top_groups") or [])[:5],
                "equipment": {
                    k: {"total": v.get("total", 0), "top_issues": (v.get("top_issues") or [])[:3]}
                    for k, v in (data.get("by_vtype") or {}).items()
                },
                "repeat_units": (data.get("top_units") or [])[:6],
                "open_alerts_sample": [
                    {"driver": c.get("driver"), "group": c.get("group"), "opened": c.get("opened")}
                    for c in (data.get("missed_cases") or [])[:5]
                ],
                "requested_sections": selected,
                "tone": tone,
                "user_focus": focus,
            }
            sys_prompt = (
                "You are a senior fleet operations analyst writing an official Kurtex Fleet Operations management report. "
                "Write clear, formal, boardroom-ready prose strictly grounded in the provided JSON telemetry. "
                "Never invent units, numbers, or facts. Use clean plain English (no markdown bold, no emojis). "
                "Return ONLY valid JSON with these exact keys:\n"
                '{"headline":"short formal title","executive_summary":["paragraph 1","paragraph 2"],'
                '"key_takeaways":["bullet 1","bullet 2","bullet 3"],'
                '"workload_narrative":"1 concise paragraph on operator and dispatch group workload",'
                '"equipment_narrative":"1 concise paragraph on truck/trailer/reefer patterns",'
                '"risk_recommendations":["action 1","action 2","action 3"]}'
            )
            user_msg = (
                f"Style: {'concise executive brief' if tone == 'executive' else 'detailed operational analysis'}.\n"
                + (f"Special focus requested by manager: {focus}\n" if focus else "")
                + "Live telemetry JSON:\n"
                + json.dumps(compact_stats, ensure_ascii=True)
            )
            try:
                raw_ai = _cf_ai(
                    [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_msg}],
                    max_tokens=750,
                    temperature=0.2,
                )
                cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw_ai or "").strip())
                m = re.search(r"\{[\s\S]*\}", cleaned)
                parsed = json.loads(m.group(0) if m else cleaned)
                if isinstance(parsed, dict) and parsed.get("executive_summary"):
                    narrative = {
                        "headline": _clean_report_str(parsed.get("headline") or fallback["headline"])[:90],
                        "executive_summary": [
                            _clean_report_str(p) for p in (parsed.get("executive_summary") if isinstance(parsed.get("executive_summary"), list) else [parsed.get("executive_summary")])
                            if _clean_report_str(p)
                        ][:3] or fallback["executive_summary"],
                        "key_takeaways": [
                            _clean_report_str(b) for b in (parsed.get("key_takeaways") or [])
                            if _clean_report_str(b)
                        ][:4] or fallback["key_takeaways"],
                        "workload_narrative": _clean_report_str(parsed.get("workload_narrative") or fallback["workload_narrative"]),
                        "equipment_narrative": _clean_report_str(parsed.get("equipment_narrative") or fallback["equipment_narrative"]),
                        "risk_recommendations": [
                            _clean_report_str(r) for r in (parsed.get("risk_recommendations") or [])
                            if _clean_report_str(r)
                        ][:4] or fallback["risk_recommendations"],
                        "source": "ai",
                    }
                    return jsonify({"data": data, "narrative": narrative})
            except Exception as ai_err:
                logger.warning("AI report draft fallback triggered: %s", ai_err)

            return jsonify({"data": data, "narrative": fallback})
        except DataUnavailable:
            raise
        except Exception as e:
            logger.error(f"api_report_ai_draft error: {e}")
            return jsonify({"error": "Unable to draft report."}), 500


    @app.route("/api/report/pdf", methods=["GET", "POST"])
    def api_report_pdf():
        """Generate a clean, text-first executive A4 PDF matching Report Studio."""
        if not session.get("user"):
            return jsonify({"error": "unauthorized"}), 401
        try:
            payload = request.get_json(silent=True) if request.method == "POST" else None
            if isinstance(payload, dict):
                period = payload.get("period", "today")
                date_from = payload.get("from", "")
                date_to = payload.get("to", "")
                raw_secs = payload.get("sections") or ["summary", "agents", "groups", "vtype", "units", "missed"]
                selected = {str(x).strip() for x in raw_secs if str(x).strip()}
                tone = str(payload.get("tone", "executive")).lower()
                focus = _clean_report_str(payload.get("focus", ""))
                custom_narrative = payload.get("narrative") if isinstance(payload.get("narrative"), dict) else None
            else:
                period = request.args.get("period", "today")
                date_from = request.args.get("from", "")
                date_to = request.args.get("to", "")
                selected = {x.strip() for x in request.args.get("sections", "summary,agents,groups,vtype,units,missed").split(",") if x.strip()}
                tone = "executive"
                focus = ""
                custom_narrative = None

            data, err = _compute_report_data(period, date_from, date_to)
            if err:
                return jsonify({"error": err[0]}), err[1]

            narrative = _build_deterministic_report_narrative(data, list(selected), tone=tone, focus=focus)
            if custom_narrative:
                if custom_narrative.get("headline"):
                    narrative["headline"] = _clean_report_str(custom_narrative["headline"])[:90]
                if isinstance(custom_narrative.get("executive_summary"), list) and custom_narrative["executive_summary"]:
                    narrative["executive_summary"] = [_clean_report_str(p) for p in custom_narrative["executive_summary"] if _clean_report_str(p)][:3]
                if isinstance(custom_narrative.get("key_takeaways"), list) and custom_narrative["key_takeaways"]:
                    narrative["key_takeaways"] = [_clean_report_str(b) for b in custom_narrative["key_takeaways"] if _clean_report_str(b)][:4]
                if custom_narrative.get("workload_narrative"):
                    narrative["workload_narrative"] = _clean_report_str(custom_narrative["workload_narrative"])
                if custom_narrative.get("equipment_narrative"):
                    narrative["equipment_narrative"] = _clean_report_str(custom_narrative["equipment_narrative"])
                if isinstance(custom_narrative.get("risk_recommendations"), list) and custom_narrative["risk_recommendations"]:
                    narrative["risk_recommendations"] = [_clean_report_str(r) for r in custom_narrative["risk_recommendations"] if _clean_report_str(r)][:4]

            from reportlab.lib import colors
            from reportlab.lib.enums import TA_LEFT, TA_RIGHT
            from reportlab.lib.pagesizes import A4
            from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
            from reportlab.lib.units import mm
            from reportlab.pdfgen import canvas as rl_canvas
            from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable

            class _NumberedCanvas(rl_canvas.Canvas):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)
                    self._saved_page_states = []

                def showPage(self):
                    self._saved_page_states.append(dict(self.__dict__))
                    self._startPage()

                def save(self):
                    num_pages = len(self._saved_page_states)
                    for state in self._saved_page_states:
                        self.__dict__.update(state)
                        self._draw_footer(num_pages)
                        super().showPage()
                    super().save()

                def _draw_footer(self, page_count):
                    w, _ = A4
                    self.saveState()
                    self.setStrokeColor(colors.HexColor("#E5E7EB"))
                    self.setLineWidth(0.5)
                    self.line(20 * mm, 14 * mm, w - 20 * mm, 14 * mm)
                    self.setFont("Helvetica", 7.5)
                    self.setFillColor(colors.HexColor("#6B7280"))
                    self.drawString(20 * mm, 9 * mm, "Kurtex Fleet Operations - Official Management Report")
                    self.drawRightString(w - 20 * mm, 9 * mm, f"Page {self._pageNumber} of {page_count}")
                    self.restoreState()

            buf = io.BytesIO()
            ink = colors.HexColor("#111827")
            ink2 = colors.HexColor("#374151")
            muted = colors.HexColor("#6B7280")
            rose = colors.HexColor("#E11D48")
            line = colors.HexColor("#E5E7EB")
            tint = colors.HexColor("#F9FAFB")

            styles = getSampleStyleSheet()
            st_kicker = ParagraphStyle("KtxKicker", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=7.5, leading=10, textColor=rose, spaceAfter=2)
            st_title = ParagraphStyle("KtxTitle", parent=styles["Title"], fontName="Helvetica-Bold", fontSize=17, leading=21, textColor=ink, alignment=TA_LEFT, spaceAfter=4)
            st_meta = ParagraphStyle("KtxMeta", parent=styles["Normal"], fontName="Helvetica", fontSize=8.5, leading=12, textColor=muted, spaceAfter=10)
            st_sec = ParagraphStyle("KtxSec", parent=styles["Heading2"], fontName="Helvetica-Bold", fontSize=10, leading=14, textColor=ink, spaceBefore=12, spaceAfter=5)
            st_body = ParagraphStyle("KtxBody", parent=styles["BodyText"], fontName="Helvetica", fontSize=9.2, leading=14, textColor=ink2, spaceAfter=6)
            st_bullet = ParagraphStyle("KtxBullet", parent=st_body, leftIndent=12, firstLineIndent=-8, spaceAfter=4)
            st_th = ParagraphStyle("KtxTh", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=7.5, leading=10, textColor=muted)
            st_th_r = ParagraphStyle("KtxThR", parent=st_th, alignment=TA_RIGHT)
            st_td = ParagraphStyle("KtxTd", parent=styles["Normal"], fontName="Helvetica", fontSize=8.6, leading=12, textColor=ink)
            st_td_r = ParagraphStyle("KtxTdR", parent=st_td, alignment=TA_RIGHT, fontName="Helvetica-Bold")
            st_kpi_lbl = ParagraphStyle("KtxKpiL", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=7, leading=9, textColor=muted)
            st_kpi_val = ParagraphStyle("KtxKpiV", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=14, leading=17, textColor=ink)

            doc = SimpleDocTemplate(
                buf,
                pagesize=A4,
                rightMargin=20 * mm,
                leftMargin=20 * mm,
                topMargin=18 * mm,
                bottomMargin=20 * mm,
                title="Kurtex Fleet Maintenance Report",
                author="Kurtex Fleet Operations",
            )

            prepared_by = _clean_report_str((session.get("user") or {}).get("first_name") or "Operations")
            gen_time = chicago_now().strftime("%B %d, %Y at %I:%M %p CT")
            story = [
                Paragraph("KURTEX FLEET OPERATIONS", st_kicker),
                Paragraph(_pdf_esc(narrative.get("headline") or "Fleet Maintenance Report"), st_title),
                Paragraph(
                    f"Period: {_pdf_esc(data.get('label', ''))}   |   Generated: {_pdf_esc(gen_time)}   |   Prepared by: {_pdf_esc(prepared_by)}",
                    st_meta,
                ),
                HRFlowable(width="100%", thickness=1.2, color=rose, spaceBefore=0, spaceAfter=10),
            ]

            sec_idx = 0
            def add_heading(text):
                nonlocal sec_idx
                sec_idx += 1
                story.append(Paragraph(f"{sec_idx}. {_pdf_esc(text)}", st_sec))

            if "summary" in selected:
                add_heading("Executive Overview")
                kpi_row = [[
                    [Paragraph("TOTAL CASES", st_kpi_lbl), Paragraph(_pdf_esc(data.get("total", 0)), st_kpi_val)],
                    [Paragraph("RESOLVED", st_kpi_lbl), Paragraph(_pdf_esc(data.get("done", 0)), st_kpi_val)],
                    [Paragraph("OPEN", st_kpi_lbl), Paragraph(_pdf_esc(data.get("open", 0)), st_kpi_val)],
                    [Paragraph("CLOSURE RATE", st_kpi_lbl), Paragraph(_pdf_esc(f"{data.get('rate', 0)}%"), st_kpi_val)],
                ]]
                kpi_tbl = Table(kpi_row, colWidths=[42.5 * mm] * 4)
                kpi_tbl.setStyle(TableStyle([
                    ("LINEABOVE", (0, 0), (-1, 0), 0.6, line),
                    ("LINEBELOW", (0, 0), (-1, 0), 0.6, line),
                    ("TOPPADDING", (0, 0), (-1, -1), 7),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                    ("LEFTPADDING", (0, 0), (-1, -1), 2),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ]))
                story.append(kpi_tbl)
                story.append(Spacer(1, 5 * mm))
                for para in (narrative.get("executive_summary") or []):
                    story.append(Paragraph(_pdf_esc(para), st_body))
                if narrative.get("key_takeaways"):
                    story.append(Spacer(1, 1.5 * mm))
                    for b in narrative["key_takeaways"]:
                        story.append(Paragraph(f"-  {_pdf_esc(b)}", st_bullet))

            def add_editorial_table(headers, rows, widths, right_cols=None):
                if not rows:
                    return
                right_cols = set(right_cols or ())
                vals = [[Paragraph(_pdf_esc(h_lbl), st_th_r if i in right_cols else st_th) for i, h_lbl in enumerate(headers)]]
                for row in rows:
                    vals.append([Paragraph(_pdf_esc(cell), st_td_r if i in right_cols else st_td) for i, cell in enumerate(row)])
                t = Table(vals, colWidths=widths, repeatRows=1, hAlign="LEFT")
                t.setStyle(TableStyle([
                    ("BACKGROUND", (0, 0), (-1, 0), tint),
                    ("LINEABOVE", (0, 0), (-1, 0), 0.6, line),
                    ("LINEBELOW", (0, 0), (-1, 0), 0.7, line),
                    ("LINEBELOW", (0, 1), (-1, -1), 0.35, line),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("TOPPADDING", (0, 0), (-1, -1), 5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                    ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ]))
                story.append(t)
                story.append(Spacer(1, 3 * mm))

            if ("agents" in selected and data.get("leaderboard")) or ("groups" in selected and data.get("top_groups")):
                add_heading("Workload & Dispatch Distribution")
                if narrative.get("workload_narrative"):
                    story.append(Paragraph(_pdf_esc(narrative["workload_narrative"]), st_body))
                if "agents" in selected and data.get("leaderboard"):
                    add_editorial_table(
                        ["OPERATOR", "CASES HANDLED"],
                        [[x.get("name", "-"), x.get("count", 0)] for x in (data.get("leaderboard") or [])[:10]],
                        [135 * mm, 35 * mm],
                        right_cols={1},
                    )
                if "groups" in selected and data.get("top_groups"):
                    add_editorial_table(
                        ["DISPATCH GROUP", "INCIDENTS"],
                        [[x.get("name", "-"), x.get("count", 0)] for x in (data.get("top_groups") or [])[:6]],
                        [135 * mm, 35 * mm],
                        right_cols={1},
                    )

            if "vtype" in selected:
                vt_rows = []
                vt_labels = {"truck": "Truck", "trailer": "Trailer", "reefer": "Reefer"}
                for vt in ("truck", "trailer", "reefer"):
                    blk = (data.get("by_vtype") or {}).get(vt) or {}
                    for x in (blk.get("top_issues") or [])[:4]:
                        vt_rows.append([vt_labels[vt], x.get("issue", "-"), x.get("count", 0)])
                if vt_rows or narrative.get("equipment_narrative"):
                    add_heading("Equipment & Failure Analysis")
                    if narrative.get("equipment_narrative"):
                        story.append(Paragraph(_pdf_esc(narrative["equipment_narrative"]), st_body))
                    add_editorial_table(["EQUIPMENT", "REPORTED ISSUE", "COUNT"], vt_rows, [30 * mm, 118 * mm, 22 * mm], right_cols={2})

            if "units" in selected and data.get("top_units"):
                add_heading("High-Frequency Units")
                add_editorial_table(
                    ["UNIT #", "EQUIPMENT", "REPORTS"],
                    [[x.get("unit", "-"), str(x.get("vtype", "Fleet")).title(), x.get("count", 0)] for x in (data.get("top_units") or [])[:10]],
                    [55 * mm, 80 * mm, 35 * mm],
                    right_cols={2},
                )

            if "missed" in selected and data.get("missed_cases"):
                add_heading("Unresolved Alerts Requiring Follow-Up")
                add_editorial_table(
                    ["DRIVER", "DISPATCH GROUP", "OPENED"],
                    [
                        [x.get("driver") or x.get("driver_name") or "-", x.get("group") or x.get("group_name") or "-", x.get("opened") or x.get("opened_at") or "-"]
                        for x in (data.get("missed_cases") or [])[:12]
                    ],
                    [58 * mm, 68 * mm, 44 * mm],
                    right_cols={2},
                )

            if narrative.get("risk_recommendations"):
                add_heading("Recommended Actions")
                for rec in narrative["risk_recommendations"]:
                    story.append(Paragraph(f"-  {_pdf_esc(rec)}", st_bullet))

            doc.build(story, canvasmaker=_NumberedCanvas)
            buf.seek(0)
            filename = "kurtex-maintenance-report-" + chicago_now().strftime("%Y-%m-%d") + ".pdf"
            return Response(
                buf.getvalue(),
                mimetype="application/pdf",
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )
        except Exception as e:
            logger.exception("report PDF generation failed")
            return jsonify({"error": "Unable to generate PDF report."}), 500


    @app.route("/api/export")
    def api_export():
        """Full-fidelity case export. Includes report fields available to authorized clients.

        Nested report/media data is JSON-encoded in a cell instead of silently dropped.
        """
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        cases = load_cases()
        preferred=["id","driver_name","driver_username","group_name","agent_name","agent_username","status",
          "opened_at","assigned_at","closed_at","response_secs","resolution_secs","description","notes",
          "vehicle_type","unit_number","report_driver","issue_text","load_type","location","priority",
          "pickup","delivery","comments","setpoint","current_temp","temp_recorder","part_number","resolution","solution",
          "close_notes","closing_notes","resolution_notes","parts_replaced","replaced_parts",
          "replaced_part_numbers","parts_recorded_at","report_text","report_data","media","report_msg_id"]
        discovered=set()
        for c in cases: discovered.update(c.keys())
        fields=[x for x in preferred if x in discovered]
        fields += sorted(x for x in discovered if x not in fields)
        out=io.StringIO();w=csv.writer(out);w.writerow(fields)
        for c in sorted(cases,key=lambda x:x.get("opened_at","") or "",reverse=True):
            row=[]
            for key in fields:
                value=c.get(key,"")
                if isinstance(value,(dict,list)):value=json.dumps(value,ensure_ascii=False,default=str)
                row.append(csv_cell(value))
            w.writerow(row)
        out.seek(0);today=chicago_now().strftime("%Y-%m-%d")
        return Response(out.getvalue(),mimetype="text/csv",headers={"Content-Disposition":f"attachment; filename=kurtex-full-{today}.csv"})

    return (api_report, api_report_ai_draft, api_report_pdf, api_export)
