from django.test import TestCase, override_settings
from django.urls import reverse
from django.contrib.staticfiles import finders

from manhour.models import Workplace
from .models import CBAircraftModel, CBTemplate


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    }
)
class CircuitBreakerOpenListTests(TestCase):
    def test_login_required(self):
        self.assertRedirects(
            self.client.get(reverse("bookmarks:cb_open_list")),
            reverse("manhour:login"),
        )

    def test_legacy_url_redirects(self):
        self.assertRedirects(
            self.client.get(reverse("manhour:cb_open_list")),
            reverse("bookmarks:cb_open_list"),
            fetch_redirect_response=False,
        )

    def test_workspace_renders_with_app_assets(self):
        Workplace.objects.create(code="SITE-A", label="Site A")
        session = self.client.session
        session["is_authenticated"] = True
        session["workplace"] = "SITE-A"
        session["user_role"] = "user"
        session.save()
        response = self.client.get(reverse("bookmarks:cb_open_list"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "bookmarks/cb_open_list.html")
        self.assertTemplateUsed(response, "manhour/base/result_base.html")
        self.assertContains(response, 'id="mobileTopbarControls"')
        self.assertNotContains(response, "bi-house-door")
        self.assertContains(response, 'class="cb-open-top-actions"')
        self.assertContains(response, "js/mobile_topbar.js")
        self.assertContains(response, "cbOpenListPasteSource")
        self.assertNotContains(response, "cbOpenListDeleteRow")
        self.assertNotContains(response, "cbOpenTemplatePicker")
        self.assertContains(response, 'id="cbOpenTemplateSave"')
        self.assertContains(response, reverse("bookmarks:cb_templates"))
        self.assertNotContains(response, 'data-col-width-input="panel-loc"')
        self.assertNotContains(response, 'data-col-width-input="cb-loc"')
        self.assertNotContains(response, 'data-col-width-input="fin"')
        for asset in ("css/bookmarks/cb_open_list.css", "js/bookmarks/cb_open_list.js"):
            self.assertContains(response, asset)
            self.assertIsNotNone(finders.find(asset))

    def test_cb_home_and_saved_documents_pages(self):
        Workplace.objects.get_or_create(code="SITE-A", defaults={"label": "Site A"})
        session = self.client.session
        session.update({"is_authenticated": True, "workplace": "SITE-A", "user_role": "user"})
        session.save()
        home = self.client.get(reverse("bookmarks:cb_home"))
        self.assertRedirects(home, reverse("bookmarks:cb_template_library"))
        saved = self.client.get(reverse("bookmarks:cb_saved_documents"))
        self.assertEqual(saved.status_code, 200)
        self.assertTemplateUsed(saved, "bookmarks/cb_saved_documents.html")
        self.assertContains(saved, "js/bookmarks/cb_saved_documents.js")

    def test_template_library_groups_templates_and_links_to_editor(self):
        Workplace.objects.get_or_create(code="SITE-A", defaults={"label": "Site A"})
        session = self.client.session
        session.update({"is_authenticated": True, "workplace": "SITE-A", "user_role": "admin"})
        session.save()
        CBAircraftModel.objects.create(code="B777")
        template = CBTemplate.objects.create(
            site="SITE-A", aircraft_model="B777", name="Engine change",
            rows=[{"panel_loc": "P11", "cb_loc": "A1", "description": "TEST"}],
        )
        response = self.client.get(reverse("bookmarks:cb_template_library"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "bookmarks/cb_template_library.html")
        self.assertContains(response, "Engine change")
        self.assertContains(response, f"aircraft_model=B777&amp;template_id={template.pk}")
        self.assertContains(response, "첫 템플릿 생성하기")
        self.assertNotContains(response, "cb-library-heading")
        self.assertContains(response, "data-aircraft-card", count=7)
        self.assertNotContains(response, "<span>기종 목록</span>", html=True)

    def test_home_redirects_to_template_library(self):
        Workplace.objects.get_or_create(code="SITE-A", defaults={"label": "Site A"})
        session = self.client.session
        session.update({"is_authenticated": True, "workplace": "SITE-A", "user_role": "admin"})
        session.save()
        response = self.client.get(reverse("bookmarks:cb_home"))
        self.assertRedirects(response, reverse("bookmarks:cb_template_library"))

    def test_template_manage_opens_requested_aircraft_and_template(self):
        Workplace.objects.get_or_create(code="SITE-A", defaults={"label": "Site A"})
        session = self.client.session
        session.update({"is_authenticated": True, "workplace": "SITE-A", "user_role": "admin"})
        session.save()
        template = CBTemplate.objects.create(
            site="SITE-A", aircraft_model="B747", name="Selected",
            rows=[{"panel_loc": "P1", "cb_loc": "A1", "description": "TEST"}],
        )
        response = self.client.get(
            reverse("bookmarks:cb_template_manage"),
            {"aircraft_model": "B747", "template_id": template.pk},
        )
        self.assertContains(response, 'id="cbManagedTemplateData"')
        self.assertContains(response, '"aircraft_model": "B747"')
        self.assertContains(response, f'"id": {template.pk}')
        self.assertContains(response, 'id="cbOpenManagedTemplateDelete"')
        self.assertContains(response, 'id="cbOpenGibun"')

    def test_aircraft_template_list_uses_dedicated_page(self):
        Workplace.objects.get_or_create(code="SITE-A", defaults={"label": "Site A"})
        session = self.client.session
        session.update({"is_authenticated": True, "workplace": "SITE-A", "user_role": "admin"})
        session.save()
        CBAircraftModel.objects.create(code="B777")
        template = CBTemplate.objects.create(
            aircraft_model="B777", name="Engine",
            rows=[{"panel_loc": "P11", "description": "TEST"}],
        )
        library = self.client.get(reverse("bookmarks:cb_template_library"))
        home_url = reverse("bookmarks:cb_aircraft_home", args=["B777"])
        template_list_url = reverse(
            "bookmarks:cb_template_aircraft_list",
            args=["B777"],
        )
        self.assertContains(library, home_url)

        home = self.client.get(home_url)
        self.assertEqual(home.status_code, 200)
        self.assertTemplateUsed(home, "bookmarks/cb_aircraft_home.html")
        self.assertContains(home, template_list_url)
        self.assertNotContains(home, 'id="cbAircraftTemplates"')
        self.assertNotContains(home, f"template_id={template.pk}")

        response = self.client.get(template_list_url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(
            response,
            "bookmarks/cb_aircraft_template_list.html",
        )
        self.assertContains(response, "Engine")
        self.assertContains(response, f"template_id={template.pk}")
        self.assertContains(response, "B777 기종별 템플릿")
        self.assertContains(response, home_url)

    def test_cb_library_pages_require_login(self):
        for name in (
            "bookmarks:cb_home",
            "bookmarks:cb_saved_documents",
            "bookmarks:cb_template_library",
            "bookmarks:cb_template_aircraft_list",
        ):
            url = (
                reverse(name, args=["B777"])
                if name == "bookmarks:cb_template_aircraft_list"
                else reverse(name)
            )
            self.assertRedirects(self.client.get(url), reverse("manhour:login"))


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    }
)
class CBTemplateTests(TestCase):
    def setUp(self):
        Workplace.objects.create(code="SITE-A", label="Site A")
        session = self.client.session
        session.update(
            {"is_authenticated": True, "workplace": "SITE-A", "user_role": "admin"}
        )
        session.save()
        self.url = reverse("bookmarks:cb_templates")
        self.aircraft_url = reverse("bookmarks:cb_aircraft_models")
        self.payload = {
            "aircraft_model": "B777",
            "name": "Engine",
            "rows": [
                {
                    "panel_loc": "P110",
                    "cb_loc": "P 23",
                    "fin": "",
                    "description": "L ENG T/R CTRL",
                },
            ],
        }

    def test_manage_page_renders(self):
        response = self.client.get(reverse("bookmarks:cb_template_manage"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "bookmarks/cb_open_list.html")
        self.assertTemplateUsed(response, "bookmarks/cb_open_list.html")
        self.assertContains(response, reverse("bookmarks:cb_templates"))
        self.assertContains(response, 'id="cbOpenManagedTemplateUpdate"')
        self.assertContains(response, 'id="cbOpenListPrint"')
        self.assertIsNotNone(finders.find("js/bookmarks/cb_open_list.js"))

    def test_create_list_multiple_and_duplicate(self):
        self.assertEqual(
            self.client.post(
                self.url, self.payload, content_type="application/json"
            ).status_code,
            201,
        )
        self.assertEqual(
            self.client.post(
                self.url, self.payload, content_type="application/json"
            ).status_code,
            409,
        )
        self.payload["name"] = "Engine 2"
        self.assertEqual(
            self.client.post(
                self.url, self.payload, content_type="application/json"
            ).status_code,
            201,
        )
        data = self.client.get(self.url, {"aircraft_model": "B777"}).json()
        self.assertEqual(len(data["templates"]), 2)
        self.assertEqual(data["templates"][0]["rows"][0]["panel_loc"], "P110")
        self.assertNotIn("cockpit", data["templates"][0]["rows"][0])

    def test_filter_site_and_model(self):
        CBTemplate.objects.create(site="SITE-B", **self.payload)
        CBTemplate.objects.create(
            site="SITE-A", **{**self.payload, "aircraft_model": "A350"}
        )
        self.assertEqual(
            self.client.get(self.url, {"aircraft_model": "B777"}).json()["templates"],
            [],
        )

    def test_template_location_marks_round_trip(self):
        self.payload["rows"][0].update(
            {"cockpit": "V", "ee": "", "etc": "V", "warning": "관련 작업 주의사항"}
        )
        created = self.client.post(
            self.url, self.payload, content_type="application/json"
        )
        self.assertEqual(created.status_code, 201)
        row = self.client.get(self.url, {"aircraft_model": "B777"}).json()["templates"][
            0
        ]["rows"][0]
        self.assertEqual([row[key] for key in ("cockpit", "ee", "etc")], ["V", "", "V"])
        self.assertEqual(row["warning"], "관련 작업 주의사항")
        self.payload["id"] = created.json()["id"]
        self.payload["rows"][0].update({"cockpit": "", "ee": "V", "etc": ""})
        self.assertEqual(
            self.client.post(
                self.url, self.payload, content_type="application/json"
            ).status_code,
            200,
        )
        row = self.client.get(self.url, {"aircraft_model": "B777"}).json()["templates"][
            0
        ]["rows"][0]
        self.assertEqual([row[key] for key in ("cockpit", "ee", "etc")], ["", "V", ""])

    def test_partial_rows_can_be_saved_for_merged_layouts(self):
        self.payload["rows"].append({"panel_loc": "P110"})
        self.assertEqual(
            self.client.post(
                self.url, self.payload, content_type="application/json"
            ).status_code,
            201,
        )
        self.assertEqual(CBTemplate.objects.get().rows[1]["panel_loc"], "P110")

    def test_completely_blank_template_does_not_save(self):
        self.payload["rows"] = [{"panel_loc": "", "cb_loc": "", "fin": "", "description": ""}]
        self.assertEqual(
            self.client.post(self.url, self.payload, content_type="application/json").status_code,
            400,
        )
        self.assertFalse(CBTemplate.objects.exists())

    def test_merge_round_trip_with_blank_covered_required_cell(self):
        self.payload["rows"][0]["_merges"] = [
            {"field": "panel_loc", "rows": 2, "cols": 1}
        ]
        self.payload["rows"].append(
            {"panel_loc": "", "cb_loc": "A2", "description": "Second"}
        )
        response = self.client.post(
            self.url, self.payload, content_type="application/json"
        )
        self.assertEqual(response.status_code, 201)
        rows = self.client.get(self.url, {"aircraft_model": "B777"}).json()[
            "templates"
        ][0]["rows"]
        self.assertEqual(rows[0]["_merges"], self.payload["rows"][0]["_merges"])
        self.assertEqual(rows[1]["panel_loc"], "")

    def test_interior_blank_template_row_is_preserved(self):
        self.payload["rows"].insert(0, {"panel_loc": "", "cb_loc": "", "fin": "", "description": ""})
        response = self.client.post(self.url, self.payload, content_type="application/json")
        self.assertEqual(response.status_code, 201)
        rows = self.client.get(self.url, {"aircraft_model": "B777"}).json()["templates"][0]["rows"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["panel_loc"], "")

    def test_invalid_merge_ranges_rejected(self):
        for merges in (
            [{"field": "panel_loc", "rows": 2, "cols": 1}],
            [{"field": "warning", "rows": 1, "cols": 2}],
            [
                {"field": "panel_loc", "rows": 1, "cols": 2},
                {"field": "cb_loc", "rows": 1, "cols": 2},
            ],
        ):
            self.payload["rows"][0]["_merges"] = merges
            response = self.client.post(
                self.url, self.payload, content_type="application/json"
            )
            self.assertEqual(response.status_code, 400)
        self.assertFalse(CBTemplate.objects.exists())

    def test_delete_only_selected_template(self):
        created = self.client.post(
            self.url, self.payload, content_type="application/json"
        ).json()
        other = CBTemplate.objects.create(
            site="SITE-A", **{**self.payload, "name": "Other"}
        )
        response = self.client.delete(
            self.url,
            {"id": created["id"], "aircraft_model": "B777"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(CBTemplate.objects.filter(pk=created["id"]).exists())
        self.assertTrue(CBTemplate.objects.filter(pk=other.pk).exists())
        self.assertIn(
            "B777", self.client.get(self.aircraft_url).json()["aircraft_models"]
        )

    def test_delete_rejects_other_site_or_aircraft(self):
        template = CBTemplate.objects.create(site="SITE-B", **self.payload)
        response = self.client.delete(
            self.url,
            {"id": template.pk, "aircraft_model": "B777"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)
        template.site = "SITE-A"
        template.save()
        response = self.client.delete(
            self.url,
            {"id": template.pk, "aircraft_model": "B747"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)
        self.assertTrue(CBTemplate.objects.filter(pk=template.pk).exists())

    def test_update_existing_template(self):
        created = self.client.post(
            self.url, self.payload, content_type="application/json"
        ).json()
        self.payload.update(
            {
                "id": created["id"],
                "original_aircraft_model": "B777",
                "aircraft_model": "B747",
                "name": "Engine updated",
            }
        )
        response = self.client.post(
            self.url, self.payload, content_type="application/json"
        )
        self.assertEqual(response.status_code, 200)
        template = CBTemplate.objects.get(pk=created["id"])
        self.assertEqual(template.name, "Engine updated")
        self.assertEqual(template.aircraft_model, "B747")
        self.assertEqual(CBTemplate.objects.count(), 1)

    def test_aircraft_model_create_rename_and_delete(self):
        models = self.client.get(self.aircraft_url).json()["aircraft_models"]
        self.assertIn("A320", models)
        response = self.client.post(
            self.aircraft_url,
            {"action": "create", "code": "a321"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        response = self.client.post(
            self.aircraft_url,
            {"action": "rename", "old_code": "A321", "new_code": "A321NEO"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        response = self.client.post(
            self.aircraft_url,
            {"action": "delete", "old_code": "A321NEO"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(
            "A321NEO", self.client.get(self.aircraft_url).json()["aircraft_models"]
        )

    def test_aircraft_model_changes_require_admin(self):
        session = self.client.session
        session["user_role"] = "user"
        session.save()
        response = self.client.post(
            self.aircraft_url,
            {"action": "create", "code": "A321"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)

    def test_login_and_csrf_required(self):
        from django.test import Client

        self.assertEqual(
            Client()
            .post(self.url, self.payload, content_type="application/json")
            .status_code,
            302,
        )
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.cookies = self.client.cookies
        self.assertEqual(
            csrf_client.post(
                self.url, self.payload, content_type="application/json"
            ).status_code,
            403,
        )
        self.assertEqual(
            Client().delete(self.url, {}, content_type="application/json").status_code,
            302,
        )
        self.assertEqual(
            csrf_client.delete(
                self.url, {}, content_type="application/json"
            ).status_code,
            403,
        )
