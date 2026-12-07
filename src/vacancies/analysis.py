"""Сопоставление известных технологий с данными, указанными в резюме."""

import re

from src.resume.schemas import Content
from src.vacancies.schemas import ProjectAdvice, RequirementMatch, VacancyAnalysisResult

# Отдельные названия важны для близких технологий: Java и JavaScript, SQL и NoSQL.
TECHNOLOGIES = {
    "Python": r"Python(?:\s*3(?:\.\d+)*)?",
    "FastAPI": r"FastAPI",
    "Django": r"Django",
    "Flask": r"Flask",
    "Java": r"Java",
    "Spring": r"Spring(?:\s+Boot)?",
    "Kotlin": r"Kotlin",
    "Go": r"Golang|Go",
    "Rust": r"Rust",
    "C++": r"C\+\+",
    "C#": r"C#",
    ".NET": r"(?:ASP)?\.NET",
    "PHP": r"PHP",
    "JavaScript": r"JavaScript|JS",
    "TypeScript": r"TypeScript|TS",
    "React": r"React(?:\.js)?",
    "Vue": r"Vue(?:\.js)?",
    "Angular": r"Angular",
    "Node.js": r"Node(?:\.js|JS)",
    "HTML": r"HTML5?",
    "CSS": r"CSS3?",
    "SQL": r"SQL",
    "PostgreSQL": r"PostgreSQL|Postgres",
    "MySQL": r"MySQL",
    "MongoDB": r"MongoDB",
    "Redis": r"Redis",
    "Elasticsearch": r"Elasticsearch",
    "RabbitMQ": r"RabbitMQ",
    "Kafka": r"Kafka",
    "Docker": r"Docker",
    "Kubernetes": r"Kubernetes|K8s",
    "Git": r"Git",
    "Linux": r"Linux",
    "CI/CD": r"CI\s*/\s*CD",
    "REST API": r"REST(?:\s+API)?",
    "GraphQL": r"GraphQL",
    "gRPC": r"gRPC",
    "AWS": r"AWS",
    "S3": r"S3",
    "Terraform": r"Terraform",
    "Prometheus": r"Prometheus",
    "Grafana": r"Grafana",
    "pytest": r"pytest",
    "SQLAlchemy": r"SQLAlchemy",
}
PATTERNS = {
    label: re.compile(rf"(?<![\w.])(?:{aliases})(?![\w+#]|\.\w)", re.IGNORECASE)
    for label, aliases in TECHNOLOGIES.items()
}


def compare_vacancy(text: str, content: Content) -> VacancyAnalysisResult:
    positions = [
        (match.start(), label)
        for label, pattern in PATTERNS.items()
        if (match := pattern.search(text))
    ]
    required = {label: PATTERNS[label] for _, label in sorted(positions)}
    skills = "\n".join([content.skills, *content.skillItems])
    matched = {label for label, pattern in required.items() if pattern.search(skills)}
    best: list[str] = []
    project_name = ""
    for project in content.projects:
        in_project = [
            label
            for label, pattern in required.items()
            if pattern.search(project.technologies)
        ]
        matched.update(in_project)
        if len(in_project) > len(best) and project.name.strip():
            best, project_name = in_project, project.name.strip()

    advice = None
    if best:
        advice = ProjectAdvice(
            projectName=project_name,
            text=f"В технологиях проекта указаны {', '.join(best)}. "
            "Уточните, какие задачи вы решали с их помощью.",
        )
    return VacancyAnalysisResult(
        requirements=[
            RequirementMatch(label=label, matched=label in matched)
            for label in required
        ],
        advice=advice,
    )
