"""Экспорт не зависит от внешних сервисов и не исполняет разметку резюме."""

import unittest

from src.resume.pdf import render_resume_pdf
from src.resume.schemas import Contacts, Content
from src.resume.utils import content_etag


class ResumePDFTests(unittest.TestCase):
    def test_cyrillic_special_characters_and_long_content(self) -> None:
        content = Content(
            contacts=Contacts(fullName="Анна Тестовая", position="Разработчик"),
            about="<script>alert(1)</script> & Python\n" + "Опыт работы. " * 700,
            skillItems=["Python", "SQL"],
        )
        pdf = render_resume_pdf(content, "Резюме")
        self.assertTrue(pdf.startswith(b"%PDF-"))
        self.assertTrue(pdf.rstrip().endswith(b"%%EOF"))
        self.assertIn(b"/FontFile2", pdf)
        self.assertGreater(len(pdf), 10000)

    def test_etag_stable_and_sensitive_to_structured_fields(self) -> None:
        content = Content()
        self.assertEqual(
            content_etag(content),
            content_etag(Content.model_validate(content.model_dump())),
        )
        changed = Content(skillItems=["SQL"])
        self.assertNotEqual(content_etag(content), content_etag(changed))
