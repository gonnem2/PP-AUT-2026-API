"""Поиск технологий из вакансии в тексте резюме."""

import re

from src.resume.schemas import Content
from src.vacancies.schemas import ProjectAdvice, RequirementMatch, VacancyAnalysisResult

# Отдельные названия важны для близких технологий: Java и JavaScript, SQL и NoSQL.
TECHNOLOGIES = {
    "Python": r"Python(?:\s*3(?:\.\d+)*)?",
    "FastAPI": r"FastAPI",
    "Django": r"Django",
    "Flask": r"Flask",
    "Django REST Framework": r"Django\s+REST\s+Framework|DRF",
    "Pydantic": r"Pydantic",
    "Alembic": r"Alembic",
    "asyncio": r"asyncio",
    "aiohttp": r"aiohttp",
    "HTTPX": r"HTTPX",
    "Celery": r"Celery",
    "Uvicorn": r"Uvicorn",
    "Gunicorn": r"Gunicorn",
    "Poetry": r"Poetry",
    "Java": r"Java",
    "Spring": r"Spring(?:\s+Boot)?",
    "Hibernate": r"Hibernate",
    "Maven": r"Maven",
    "Gradle": r"Gradle",
    "JUnit": r"JUnit",
    "Kotlin": r"Kotlin",
    "Go": r"Golang|Go",
    "Rust": r"Rust",
    "C++": r"C\+\+",
    "C#": r"C#",
    ".NET": r"(?:ASP)?\.NET",
    "PHP": r"PHP",
    "Laravel": r"Laravel",
    "Symfony": r"Symfony",
    "Ruby": r"Ruby",
    "Ruby on Rails": r"Ruby\s+on\s+Rails|Rails",
    "Scala": r"Scala",
    "Swift": r"Swift",
    "Objective-C": r"Objective-C",
    "JavaScript": r"JavaScript|JS",
    "TypeScript": r"TypeScript|TS",
    "React": r"React(?:\.js)?",
    "React Native": r"React\s+Native",
    "Next.js": r"Next\.?js",
    "Redux": r"Redux(?:\s+Toolkit)?",
    "Vue": r"Vue(?:\.js)?",
    "Nuxt": r"Nuxt(?:\.js)?",
    "Svelte": r"Svelte(?:Kit)?",
    "Vite": r"Vite",
    "Webpack": r"Webpack",
    "Angular": r"Angular",
    "Node.js": r"Node(?:\.js|JS)",
    "Express.js": r"Express(?:\.js|JS)",
    "NestJS": r"Nest\.?JS",
    "Tailwind CSS": r"Tailwind(?:\s+CSS)?",
    "Playwright": r"Playwright",
    "Cypress": r"Cypress",
    "Selenium": r"Selenium",
    "Jest": r"Jest",
    "Vitest": r"Vitest",
    "HTML": r"HTML5?",
    "CSS": r"CSS3?",
    "SQL": r"SQL",
    "PostgreSQL": r"PostgreSQL|Postgres",
    "pgvector": r"pgvector",
    "PL/pgSQL": r"PL\s*/\s*pgSQL",
    "MySQL": r"MySQL",
    "MariaDB": r"MariaDB",
    "Microsoft SQL Server": r"(?:Microsoft\s+)?SQL\s+Server|MSSQL",
    "Oracle Database": r"Oracle\s+(?:Database|DB)",
    "SQLite": r"SQLite",
    "ClickHouse": r"ClickHouse",
    "Cassandra": r"Cassandra",
    "DynamoDB": r"DynamoDB",
    "MongoDB": r"MongoDB",
    "Redis": r"Redis",
    "Elasticsearch": r"Elasticsearch",
    "OpenSearch": r"OpenSearch",
    "Neo4j": r"Neo4j",
    "Qdrant": r"Qdrant",
    "Milvus": r"Milvus",
    "Memcached": r"Memcached",
    "RabbitMQ": r"RabbitMQ",
    "Kafka": r"Kafka",
    "Redis Streams": r"Redis\s+Streams",
    "NATS": r"NATS",
    "Redpanda": r"Redpanda",
    "ActiveMQ": r"ActiveMQ",
    "Apache Airflow": r"(?:Apache\s+)?Airflow",
    "Apache Spark": r"Apache\s+Spark|PySpark",
    "Apache Flink": r"(?:Apache\s+)?Flink",
    "Docker": r"Docker",
    "Docker Compose": r"Docker[\s-]+Compose",
    "Podman": r"Podman",
    "Kubernetes": r"Kubernetes|K8s",
    "Helm": r"Helm",
    "Argo CD": r"Argo\s*CD",
    "Istio": r"Istio",
    "Git": r"Git",
    "GitHub Actions": r"GitHub\s+Actions",
    "GitLab CI": r"GitLab\s+CI(?:\s*/\s*CD)?",
    "Jenkins": r"Jenkins",
    "Linux": r"Linux",
    "Bash": r"Bash",
    "PowerShell": r"PowerShell",
    "CI/CD": r"CI\s*/\s*CD",
    "REST API": r"REST(?:\s+API)?",
    "GraphQL": r"GraphQL",
    "gRPC": r"gRPC",
    "Protobuf": r"Protobuf|Protocol\s+Buffers",
    "WebSocket": r"WebSockets?",
    "OpenAPI": r"OpenAPI|Swagger",
    "OAuth": r"OAuth(?:\s*2(?:\.0)?)?",
    "OpenID Connect": r"OpenID\s+Connect|OIDC",
    "JWT": r"JWT",
    "mTLS": r"mTLS|Mutual\s+TLS",
    "Nginx": r"Nginx",
    "Traefik": r"Traefik",
    "HAProxy": r"HAProxy",
    "AWS": r"AWS",
    "S3": r"S3",
    "Amazon SQS": r"(?:Amazon\s+|AWS\s+)?SQS",
    "AWS Lambda": r"(?:AWS|Amazon)\s+Lambda",
    "MinIO": r"MinIO",
    "SeaweedFS": r"SeaweedFS",
    "Microsoft Azure": r"(?:Microsoft\s+)?Azure",
    "Google Cloud": r"Google\s+Cloud(?:\s+Platform)?|GCP",
    "Yandex Cloud": r"Yandex\s+Cloud",
    "Terraform": r"Terraform",
    "Ansible": r"Ansible",
    "HashiCorp Vault": r"HashiCorp\s+Vault",
    "OpenBao": r"OpenBao",
    "Prometheus": r"Prometheus",
    "Grafana": r"Grafana",
    "Grafana Loki": r"Grafana\s+Loki",
    "OpenTelemetry": r"OpenTelemetry|OTel",
    "Jaeger": r"Jaeger",
    "Sentry": r"Sentry",
    "Zabbix": r"Zabbix",
    "pytest": r"pytest",
    "SQLAlchemy": r"SQLAlchemy",
    "asyncpg": r"asyncpg",
    "Pandas": r"Pandas",
    "NumPy": r"NumPy",
    "SciPy": r"SciPy",
    "scikit-learn": r"scikit-learn|sklearn",
    "PyTorch": r"PyTorch",
    "TensorFlow": r"TensorFlow",
    "Keras": r"Keras",
    "Hugging Face": r"Hugging\s*Face",
    "Ollama": r"Ollama",
    "LangChain": r"LangChain",
    "OpenCV": r"OpenCV",
    "FFmpeg": r"FFmpeg",
}
PATTERNS = {
    label: re.compile(rf"(?<![\w.])(?:{aliases})(?![\w+#]|\.\w)", re.IGNORECASE)
    for label, aliases in TECHNOLOGIES.items()
}


def resume_text(content: Content) -> str:
    fields = [
        content.contacts.position,
        content.about,
        content.skills,
        *content.skillItems,
        content.education,
        content.additional,
    ]
    for experience in content.experience:
        fields.extend((experience.company, experience.role, experience.achievements))
    for education in content.educationEntries:
        fields.extend((education.institution, education.specialty))
    for entry in content.additionalEntries:
        fields.extend((entry.title, entry.description))
    # Разделитель сохраняет границы полей для составных названий вроде REST API.
    return "\0".join(fields)


def compare_vacancy(text: str, content: Content) -> VacancyAnalysisResult:
    positions = [
        (match.start(), label)
        for label, pattern in PATTERNS.items()
        if (match := pattern.search(text))
    ]
    required = {label: PATTERNS[label] for _, label in sorted(positions)}
    if not required:
        return VacancyAnalysisResult(requirements=[], advice=None)

    profile_text = resume_text(content)
    matched = {
        label for label, pattern in required.items() if pattern.search(profile_text)
    }
    best: list[str] = []
    project_name = ""
    for project in content.projects:
        project_text = f"{project.name}\0{project.technologies}\0{project.contribution}"
        in_project = [
            label for label, pattern in required.items() if pattern.search(project_text)
        ]
        matched.update(in_project)
        if len(in_project) > len(best) and project.name.strip():
            best, project_name = in_project, project.name.strip()

    advice = None
    if best:
        advice = ProjectAdvice(
            projectName=project_name,
            text=f"В проекте упоминаются {', '.join(best)}. "
            "Уточните, какие задачи вы решали с их помощью.",
        )
    return VacancyAnalysisResult(
        requirements=[
            RequirementMatch(label=label, matched=label in matched)
            for label in required
        ],
        advice=advice,
    )
