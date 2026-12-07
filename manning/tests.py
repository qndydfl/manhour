from django.test import TestCase
from django.urls import reverse

from manhour.models import WorkSession as ManhourWorkSession
from manhour.models import MaintenanceTeam, Workplace

from .models import (
    AreaTemplate,
    AreaTemplateItem,
    Manning,
    SessionArea,
    WorkSession,
    WorkPackage,
)


class WorkplaceIsolationTests(TestCase):
    def setUp(self):
        Workplace.objects.create(code="SITE-A", label="Site A")
        Workplace.objects.create(code="SITE-B", label="Site B")
        self.site_a_session = WorkSession.objects.create(
            name="SESSION-SITE-A-ONLY",
            site="SITE-A",
        )
        self.site_b_session = WorkSession.objects.create(
            name="SESSION-SITE-B-ONLY",
            site="SITE-B",
        )

        browser_session = self.client.session
        browser_session["is_authenticated"] = True
        browser_session["user_role"] = "admin"
        browser_session["workplace"] = "SITE-A"
        browser_session.save()

    def test_account_menu_uses_shared_links_with_team_groups(self):
        team = MaintenanceTeam.objects.create(name="Maintenance Team A")
        Workplace.objects.filter(code="SITE-A").update(team=team)
        response = self.client.get(reverse("manning:manning_list"))
        self.assertTemplateUsed(response, "manhour/partials/portal_account_links.html")
        self.assertContains(response, 'id="manningWorkplaceSelect"')
        self.assertContains(response, '<optgroup label="Maintenance Team A">')
        self.assertContains(response, reverse("manhour:admin_entry"))

    def test_list_contains_active_sessions_from_all_workplaces(self):
        response = self.client.get(reverse("manning:manning_list"))

        session_ids = [session.id for session in response.context["active_sessions"]]
        self.assertCountEqual(
            session_ids,
            [self.site_a_session.id, self.site_b_session.id],
        )

    def test_mobile_list_renders_expanded_session_cards(self):
        self.site_a_session.aircraft_reg = "HL1234"
        self.site_a_session.work_package_name = "A-Check"
        self.site_a_session.save(update_fields=["aircraft_reg", "work_package_name"])

        response = self.client.get(reverse("manning:manning_list"))

        self.assertContains(response, '<article class="manning-session-card">', count=2)
        self.assertNotContains(response, 'data-mobile-fold-title="HL1234 · A-Check"')

    def test_dashboard_allows_reading_session_from_another_workplace(self):
        response = self.client.get(
            reverse("manning:manning_dashboard", args=[self.site_b_session.id])
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["is_same_site"])
        self.assertNotContains(
            response,
            reverse("manning:manning_dashboard_edit", args=[self.site_b_session.id]),
        )
        self.assertContains(response, "manning-dashboard-memo-section")
        self.assertContains(response, 'id="mobileTopbarControls"')
        self.assertNotContains(response, "bi-house-door")
        self.assertContains(response, 'class="manning-topbar-right"')
        self.assertContains(response, "js/mobile_topbar.js")
        self.assertNotContains(response, 'data-mobile-fold-title="세션 메모"')

    def test_other_workplace_session_hides_edit_and_delete_controls(self):
        response = self.client.get(reverse("manning:manning_list"))
        content = response.content.decode()

        self.assertNotIn(
            reverse("manning:update_session", args=[self.site_b_session.id]),
            content,
        )
        self.assertNotIn(
            reverse("manning:delete_session", args=[self.site_b_session.id]),
            content,
        )
        self.assertIn(
            reverse("manning:update_session", args=[self.site_a_session.id]),
            content,
        )

    def test_other_workplace_cannot_open_edit_page_or_delete_session(self):
        edit_response = self.client.get(
            reverse("manning:update_session", args=[self.site_b_session.id])
        )
        delete_response = self.client.post(
            reverse("manning:delete_session", args=[self.site_b_session.id])
        )

        self.assertEqual(edit_response.status_code, 404)
        self.assertEqual(delete_response.status_code, 404)
        self.assertTrue(WorkSession.objects.filter(id=self.site_b_session.id).exists())

    def test_area_update_rejects_area_from_another_workplace(self):
        area = SessionArea.objects.create(
            session=self.site_b_session,
            name="Other site area",
        )

        response = self.client.post(
            reverse("manning:update_area", args=[area.id]),
            {"name": "Changed", "position": SessionArea.POSITION_LEFT},
        )

        self.assertEqual(response.status_code, 404)
        area.refresh_from_db()
        self.assertEqual(area.name, "Other site area")

    def test_manning_update_rejects_row_from_another_workplace(self):
        area = SessionArea.objects.create(session=self.site_b_session, name="Area")
        row = Manning.objects.create(area=area, worker_name="Worker", hours=1)

        response = self.client.post(
            reverse("manning:update_manning_hours", args=[row.id]),
            {"hours": "9"},
        )

        self.assertEqual(response.status_code, 404)
        row.refresh_from_db()
        self.assertEqual(float(row.hours), 1.0)

    def test_deleting_manning_session_keeps_linked_manhour_session(self):
        manhour_session = ManhourWorkSession.objects.create(
            name="Linked",
            site="SITE-A",
        )
        self.site_a_session.manhour_session = manhour_session
        self.site_a_session.save(update_fields=["manhour_session"])

        response = self.client.post(
            reverse("manning:delete_session", args=[self.site_a_session.id])
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(ManhourWorkSession.objects.filter(id=manhour_session.id).exists())

    def test_memo_only_save_keeps_area_assignments(self):
        area = SessionArea.objects.create(session=self.site_a_session, name="ENG 1")
        worker = Manning.objects.create(area=area, worker_name="Worker A")
        url = reverse("manning:area_bulk_edit", args=[self.site_a_session.id])
        response = self.client.post(
            url,
            {
                "save_scope": "memo",
                "morning_tool": "Updated memo",
                "memo_label_morning_tool": "Updated title",
                "memo_hidden": ["sec_special"],
                "memo_custom_section": ["sec_morning", "sec_morning", "sec_special"],
                "memo_custom_label": ["추가 항목", "", "숨긴 항목"],
                "memo_custom_text": ["추가한 내용", "제목 없이 입력한 내용", "복원용 내용"],
                "area_id": [area.id],
                "area_delete": [area.id],
            },
        )
        self.assertRedirects(response, url, fetch_redirect_response=False)
        self.site_a_session.refresh_from_db()
        self.assertEqual(self.site_a_session.morning_tool, "Updated memo")
        self.assertEqual(self.site_a_session.memo_labels["morning_tool"], "Updated title")
        self.assertTrue(Manning.objects.filter(pk=worker.pk, area=area).exists())
        edit = self.client.get(url)
        self.assertContains(edit, "메모 저장 완료")
        self.assertNotContains(edit, "전체 메모를 저장했습니다.")
        self.assertNotContains(self.client.get(url), "메모 저장 완료")
        self.assertContains(edit, 'settingsPanel.addEventListener("click"')
        self.assertContains(edit, 'id="memoCustomRowTemplate"')
        self.assertEqual(
            edit.context["memo_custom"]["sec_morning"],
            [
                {"label": "추가 항목", "text": "추가한 내용"},
                {"label": "", "text": "제목 없이 입력한 내용"},
            ],
        )
        self.assertContains(edit, "추가한 내용")
        self.assertEqual(
            edit.context["memo_custom"]["sec_special"],
            [{"label": "숨긴 항목", "text": "복원용 내용"}],
        )
        self.assertNotIn("복원용 내용", self.site_a_session.memo)

    def test_memo_items_can_be_deleted_and_custom_lines_added(self):
        url = reverse("manning:area_bulk_edit", args=[self.site_a_session.id])
        response = self.client.post(
            url,
            {
                "next": "edit",
                "morning_tool": "should be cleared",
                "morning_material": "keep me",
                "memo_label_sec_morning": "AM",
                "memo_hidden": ["morning_tool"],
                "memo_custom_section": ["sec_morning", "sec_morning"],
                "memo_custom_label": ["Extra", ""],
                "memo_custom_text": ["<b>x</b>", ""],
                **{
                    f"memo_label_{key}": ""
                    for key in (
                        "sec_important",
                        "morning_tool",
                        "morning_material",
                        "morning_bench",
                        "morning_towing",
                        "sec_afternoon",
                        "afternoon_cleanup",
                        "afternoon_card",
                        "afternoon_towing",
                        "sec_special",
                    )
                },
            },
        )
        self.assertEqual(response.status_code, 302)

        session = WorkSession.objects.get(id=self.site_a_session.id)
        self.assertEqual(session.morning_tool, "")
        self.assertEqual(session.morning_material, "keep me")
        self.assertEqual(session.memo_labels["_hidden"], ["morning_tool"])
        self.assertEqual(
            session.memo_labels["_custom"],
            {"sec_morning": [{"label": "Extra", "text": "<b>x</b>"}]},
        )
        self.assertIn("Extra", session.memo)
        self.assertNotIn("<b>x</b>", session.memo)

        dashboard = self.client.get(
            reverse("manning:manning_dashboard", args=[session.id])
        )
        self.assertContains(dashboard, "Extra")
        self.assertContains(dashboard, "&lt;b&gt;x&lt;/b&gt;")
        edit = self.client.get(url)
        self.assertEqual(edit.status_code, 200)

    def test_admin_memo_defaults_apply_to_sessions_and_can_be_overridden(self):
        save_url = reverse("manning:memo_default_save", args=[self.site_a_session.id])
        response = self.client.post(
            save_url,
            {
                "memo_label_sec_important": "[전달]",
                "memo_hidden": ["morning_tool"],
                "memo_custom_section": ["sec_morning"],
                "memo_custom_label": ["Extra"],
                "memo_custom_text": ["ignored"],
            },
        )
        self.assertEqual(response.status_code, 200)

        fresh = WorkSession.objects.create(name="NEW", site="SITE-A")
        edit = self.client.get(reverse("manning:area_bulk_edit", args=[fresh.id]))
        self.assertEqual(edit.context["memo_labels"]["sec_important"], "[전달]")
        self.assertEqual(
            edit.context["memo_custom"], {"sec_morning": [{"label": "Extra", "text": ""}]}
        )
        self.assertIn("morning_tool", edit.context["memo_hidden"])

        self.client.post(
            reverse("manning:area_bulk_edit", args=[fresh.id]),
            {"next": "edit", "memo_label_sec_important": ""},
        )
        edit = self.client.get(reverse("manning:area_bulk_edit", args=[fresh.id]))
        self.assertNotIn("morning_tool", edit.context["memo_hidden"])

    def test_non_admin_cannot_save_memo_defaults(self):
        browser_session = self.client.session
        browser_session["user_role"] = "user"
        browser_session.save()
        response = self.client.post(
            reverse("manning:memo_default_save", args=[self.site_a_session.id]), {}
        )
        self.assertEqual(response.status_code, 403)


class AreaTemplateSelectionTests(TestCase):
    def setUp(self):
        Workplace.objects.create(code="SITE-A", label="Site A")
        browser_session = self.client.session
        browser_session["is_authenticated"] = True
        browser_session["user_role"] = "admin"
        browser_session["workplace"] = "SITE-A"
        browser_session.save()

        self.area_template = AreaTemplate.objects.create(
            key="기본-구성",
            label="기본 구성",
        )
        AreaTemplateItem.objects.create(
            template=self.area_template,
            name="LEFT WING",
            position=SessionArea.POSITION_LEFT,
        )
        work_package, _created = WorkPackage.objects.get_or_create(name="A-Check")
        work_package.area_templates.add(self.area_template)

    def test_create_page_uses_database_id_for_template_control(self):
        response = self.client.get(reverse("manning:create_session"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'form="createSessionForm"')
        self.assertContains(response, "Create Session")
        self.assertContains(response, f'id="tpl_{self.area_template.id}"')
        self.assertContains(response, f'for="tpl_{self.area_template.id}"')
        self.assertContains(response, 'data-work-packages="A-Check"')
        self.assertContains(response, 'data-mobile-fold-title="02 · 기본 구성 템플릿"')

    def test_admin_created_work_package_appears_in_create_form(self):
        WorkPackage.objects.create(name="C-Check", sort_order=10)

        response = self.client.get(reverse("manning:create_session"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<option value="C-Check">C-Check</option>')

    def test_missing_selection_keeps_template_options_visible(self):
        response = self.client.post(
            reverse("manning:create_session"),
            {
                "work_package_name": "A-Check",
                "aircraft_reg": "HL1234",
                "block_check": WorkSession.BLOCK_CHECK_1A,
                "shift_type": WorkSession.SHIFT_1,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "구역 템플릿 선택은 필수입니다.")
        self.assertContains(response, f'id="tpl_{self.area_template.id}"')

    def test_selected_template_creates_its_areas(self):
        response = self.client.post(
            reverse("manning:create_session"),
            {
                "work_package_name": "A-Check",
                "aircraft_reg": "HL1234",
                "block_check": WorkSession.BLOCK_CHECK_1A,
                "shift_type": WorkSession.SHIFT_1,
                "area_template": self.area_template.key,
            },
        )

        created_session = WorkSession.objects.get(aircraft_reg="HL1234")
        self.assertRedirects(
            response,
            reverse("manning:manning_dashboard", args=[created_session.id]),
        )
        self.assertTrue(
            created_session.areas.filter(
                name="LEFT WING",
                position=SessionArea.POSITION_LEFT,
            ).exists()
        )

    def test_template_not_connected_to_package_is_rejected(self):
        other_template = AreaTemplate.objects.create(
            key="engine-change-only",
            label="Engine Change Only",
        )
        AreaTemplateItem.objects.create(
            template=other_template,
            name="ENGINE",
            position=SessionArea.POSITION_NONE,
        )

        response = self.client.post(
            reverse("manning:create_session"),
            {
                "work_package_name": "A-Check",
                "aircraft_reg": "HL5678",
                "block_check": WorkSession.BLOCK_CHECK_1A,
                "shift_type": WorkSession.SHIFT_1,
                "area_template": other_template.key,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            "선택한 Work Package에서 사용할 수 없는 템플릿입니다.",
        )
        self.assertFalse(WorkSession.objects.filter(aircraft_reg="HL5678").exists())

    def test_engine_change_does_not_require_visible_block_check(self):
        engine_template = AreaTemplate.objects.create(
            key="ENG CHANGE",
            label="ENG CHANGE",
        )
        AreaTemplateItem.objects.create(
            template=engine_template,
            name="ENGINE",
            position=SessionArea.POSITION_NONE,
        )
        engine_package, _created = WorkPackage.objects.get_or_create(
            name="Engine-Change",
        )
        engine_package.area_templates.add(engine_template)

        response = self.client.post(
            reverse("manning:create_session"),
            {
                "work_package_name": "Engine-Change",
                "aircraft_reg": "HL9876",
                "shift_type": WorkSession.SHIFT_1,
                "area_template": engine_template.key,
            },
        )

        created_session = WorkSession.objects.get(aircraft_reg="HL9876")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(created_session.block_check, WorkSession.BLOCK_CHECK_1A)
