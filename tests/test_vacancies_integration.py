"""Отклики проверяются только на отдельной мигрированной PostgreSQL."""

import os
import unittest
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from src.common.db.models import User
from src.main import app
from src.settings import settings


@unittest.skipUnless(
    os.getenv("RUN_INTEGRATION") == "1", "Нужны отдельные PostgreSQL и Redis"
)
class VacancyIntegrationTests(unittest.TestCase):
    def test_persistence_ownership_snapshot_and_partial_update(self) -> None:
        user_ids: list[int] = []
        refresh_tokens: list[str] = []
        try:
            with TestClient(app) as client:
                headers = []
                for _ in range(2):
                    email = f"vacancy-{uuid4().hex}@example.com"
                    created = client.post(
                        "/api/v1/users",
                        json={
                            "name": "Тест откликов",
                            "email": email,
                            "password": "test-only-password",
                        },
                    )
                    self.assertEqual(created.status_code, 201, created.text)
                    user_ids.append(created.json()["id"])
                    login = client.post(
                        "/api/v1/login",
                        json={"email": email, "password": "test-only-password"},
                    )
                    self.assertEqual(login.status_code, 200, login.text)
                    tokens = login.json()
                    refresh_tokens.append(tokens["refresh_token"])
                    headers.append(
                        {"Authorization": f"Bearer {tokens['access_token']}"}
                    )
                owner, other = headers
                self.assertEqual(
                    client.get("/api/v1/vacancies", headers=owner).json(), []
                )
                resume = client.post(
                    "/api/v1/resumes",
                    json={"title": "Отправленная версия"},
                    headers=owner,
                ).json()
                foreign_resume = client.post(
                    "/api/v1/resumes", json={"title": "Чужое резюме"}, headers=other
                ).json()
                resume_path = f"/api/v1/resumes/{resume['id']}"
                content = client.get(resume_path + "/content", headers=owner).json()
                content["about"] = "Исходный опыт"
                content["skills"] = "Python, JavaScript"
                content["skillItems"] = ["Postgres"]
                content["projects"] = [
                    {
                        "id": "project",
                        "name": "Веб-приложение",
                        "technologies": "React.js",
                    }
                ]
                self.assertEqual(
                    client.put(
                        resume_path + "/content", json=content, headers=owner
                    ).status_code,
                    204,
                )
                payload = {
                    "company": "Компания",
                    "position": "Python-разработчик",
                    "url": "https://example.com/job",
                    "description": "Реальная вакансия",
                    "notes": "Позвонить",
                    "nextStepDate": "2026-11-20",
                    "status": "sent",
                    "resumeId": resume["id"],
                }
                response = client.post("/api/v1/vacancies", json=payload, headers=owner)
                self.assertEqual(response.status_code, 201, response.text)
                vacancy = response.json()
                path = f"/api/v1/vacancies/{vacancy['id']}"
                tasks_path = path + "/tasks"
                self.assertEqual(client.get(tasks_path, headers=owner).json(), [])
                self.assertEqual(client.get(tasks_path).status_code, 401)
                self.assertEqual(client.get(tasks_path, headers=other).status_code, 404)
                self.assertEqual(
                    client.post(
                        tasks_path, json={"text": "   "}, headers=owner
                    ).status_code,
                    422,
                )
                self.assertEqual(
                    client.post(
                        tasks_path, json={"text": "Чужая задача"}, headers=other
                    ).status_code,
                    404,
                )
                added = client.post(
                    tasks_path, json={"text": "  Позвонить рекрутеру  "}, headers=owner
                )
                self.assertEqual(added.status_code, 201, added.text)
                task = added.json()
                self.assertEqual(task["text"], "Позвонить рекрутеру")
                self.assertFalse(task["completed"])
                task_path = f"{tasks_path}/{task['id']}"
                second = client.post(
                    "/api/v1/vacancies",
                    json={"company": "Другая компания", "position": "Разработчик"},
                    headers=owner,
                )
                self.assertEqual(second.status_code, 201, second.text)
                wrong_path = (
                    f"/api/v1/vacancies/{second.json()['id']}/tasks/{task['id']}"
                )
                self.assertEqual(
                    client.patch(
                        wrong_path, json={"completed": True}, headers=owner
                    ).status_code,
                    404,
                )
                self.assertEqual(
                    client.delete(
                        f"/api/v1/vacancies/{second.json()['id']}", headers=owner
                    ).status_code,
                    204,
                )
                self.assertEqual(
                    client.delete(task_path, headers=other).status_code, 404
                )
                for completed in (True, True, False):
                    marked = client.patch(
                        task_path, json={"completed": completed}, headers=owner
                    )
                    self.assertEqual(marked.status_code, 200, marked.text)
                    self.assertEqual(
                        client.get(tasks_path, headers=owner).json(),
                        [task | {"completed": completed}],
                    )
                self.assertEqual(
                    client.delete(task_path, headers=owner).status_code, 204
                )
                self.assertEqual(client.get(tasks_path, headers=owner).json(), [])
                snapshot_path = path + "/resume-snapshot"
                self.assertEqual(vacancy["resumeTitle"], "Отправленная версия")
                analysis_path = "/api/v1/adaptation/analyze"
                analysis = {
                    "vacancyText": "React.js, TypeScript, PostgreSQL, Java, Python 3.13 и React",
                    "resumeId": resume["id"],
                    "vacancyId": vacancy["id"],
                }
                result = client.post(analysis_path, json=analysis, headers=owner)
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(
                    result.json()["requirements"],
                    [
                        {"label": "React", "matched": True},
                        {"label": "TypeScript", "matched": False},
                        {"label": "PostgreSQL", "matched": True},
                        {"label": "Java", "matched": False},
                        {"label": "Python", "matched": True},
                    ],
                )
                self.assertEqual(
                    result.json()["advice"]["projectName"], "Веб-приложение"
                )
                self.assertEqual(
                    client.post(analysis_path, json=analysis).status_code, 401
                )
                for headers_, changes in (
                    (owner, {"resumeId": foreign_resume["id"]}),
                    (other, {"resumeId": foreign_resume["id"]}),
                ):
                    self.assertEqual(
                        client.post(
                            analysis_path, json=analysis | changes, headers=headers_
                        ).status_code,
                        404,
                    )
                self.assertEqual(
                    client.post(
                        analysis_path,
                        json=analysis | {"vacancyText": "  "},
                        headers=owner,
                    ).status_code,
                    422,
                )
                self.assertEqual(
                    client.post(
                        analysis_path,
                        json=analysis
                        | {"vacancyText": "Внимательность", "vacancyId": None},
                        headers=owner,
                    ).json(),
                    {"requirements": [], "advice": None},
                )
                # Новый HTTP-запрос читает запись из другой транзакции.
                self.assertEqual(
                    client.get(path, headers=owner).json()["notes"], "Позвонить"
                )
                self.assertEqual(
                    client.get("/api/v1/vacancies", headers=other).json(), []
                )
                for method, suffix, data in (
                    ("GET", "", None),
                    ("PATCH", "", {"status": "offer"}),
                    ("DELETE", "", None),
                    ("GET", "/resume-snapshot", None),
                ):
                    self.assertEqual(
                        client.request(
                            method, path + suffix, headers=other, json=data
                        ).status_code,
                        404,
                    )
                invalid = client.post(
                    "/api/v1/vacancies",
                    json=payload | {"resumeId": foreign_resume["id"]},
                    headers=owner,
                )
                self.assertEqual(invalid.status_code, 404)
                self.assertEqual(
                    client.patch(
                        path, json={"resumeId": foreign_resume["id"]}, headers=owner
                    ).status_code,
                    404,
                )
                self.assertEqual(
                    client.get(path, headers=owner).json()["resumeId"], resume["id"]
                )
                content["about"] = "Изменённый опыт"
                client.put(resume_path + "/content", json=content, headers=owner)
                client.patch(
                    resume_path, json={"title": "Новое название"}, headers=owner
                )
                snapshot = client.get(snapshot_path, headers=owner).json()
                self.assertEqual(snapshot["title"], "Отправленная версия")
                self.assertEqual(snapshot["content"]["about"], "Исходный опыт")
                self.assertEqual(
                    client.delete(resume_path, headers=owner).status_code, 204
                )
                updated = client.patch(
                    path, json={"status": "interview"}, headers=owner
                )
                self.assertEqual(updated.status_code, 200, updated.text)
                self.assertEqual(updated.json()["notes"], "Позвонить")
                self.assertEqual(updated.json()["nextStepDate"], "2026-11-20")
                rescheduled = client.patch(
                    path, json={"nextStepDate": "2026-12-10"}, headers=owner
                )
                self.assertEqual(rescheduled.status_code, 200, rescheduled.text)
                self.assertEqual(
                    client.get(path, headers=owner).json()["nextStepDate"], "2026-12-10"
                )
                self.assertEqual(rescheduled.json()["status"], "interview")
                self.assertEqual(rescheduled.json()["notes"], "Позвонить")
                self.assertEqual(
                    client.get(snapshot_path, headers=owner).json(), snapshot
                )
                self.assertEqual(
                    client.patch(
                        path,
                        json={"resumeId": resume["id"], "notes": "Снимок сохранён"},
                        headers=owner,
                    ).status_code,
                    200,
                )
                self.assertEqual(
                    client.get(snapshot_path, headers=owner).json(), snapshot
                )
                self.assertEqual(
                    len(
                        client.get(
                            "/api/v1/vacancies?status=interview", headers=owner
                        ).json()
                    ),
                    1,
                )
                self.assertEqual(
                    client.get("/api/v1/vacancies?status=sent", headers=owner).json(),
                    [],
                )
                cleared = client.patch(
                    path, json={"resumeId": None, "nextStepDate": None}, headers=owner
                ).json()
                self.assertIsNone(cleared["resumeId"])
                self.assertIsNone(cleared["resumeTitle"])
                self.assertIsNone(cleared["nextStepDate"])
                self.assertEqual(
                    client.get(snapshot_path, headers=owner).status_code, 404
                )
                self.assertEqual(client.delete(path, headers=owner).status_code, 204)
                self.assertEqual(client.get(path, headers=owner).status_code, 404)
                self.assertEqual(
                    client.get("/api/v1/vacancies", headers=owner).json(), []
                )
                for token in refresh_tokens:
                    client.post("/api/v1/logout", json={"refresh_token": token})
        finally:
            import asyncio

            async def cleanup() -> None:
                engine = create_async_engine(
                    settings.db_settings.dsn, poolclass=NullPool
                )
                try:
                    async with engine.begin() as db:
                        await db.execute(delete(User).where(User.id.in_(user_ids)))
                finally:
                    await engine.dispose()

            asyncio.run(cleanup())
