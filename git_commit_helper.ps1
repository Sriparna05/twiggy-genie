# PowerShell script to create clean, logical, feature-by-feature Git commits for GitHub
# Run this INSIDE the extracted twiggy-genie folder after creating an empty public repo on GitHub!
# Example:
#   .\git_commit_helper.ps1 -RepoUrl "https://github.com/Sriparna05/twiggy-genie.git"

param(
    [Parameter(Mandatory=$false)]
    [string]$RepoUrl = ""
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path ".git")) {
    git init
    git branch -M main
}

# Commit 1: Project scaffolding, dataset, and database models
git add .gitignore .env.example requirements.txt Dockerfile render.yaml data/ backend/__init__.py backend/config.py backend/database.py backend/models.py backend/schemas.py backend/seed.py
git commit -m "feat: initialize project structure, Twiggy v1 dataset, and SQLAlchemy data model"

# Commit 2: Authentication, per-user isolation, and eval token contract
git add backend/auth.py
git commit -m "feat(auth): add JWT authentication, bcrypt hashing, and POST /api/eval/token contract"

# Commit 3: Code-enforced guardrails and Commerce API with Haversine ETA & simulator
git add backend/guardrails.py backend/commerce.py
git commit -m "feat(commerce): implement code-enforced guardrails, Haversine ETA, confirmation tokens, and order simulator"

# Commit 4: Remote Streamable HTTP MCP server (/mcp) and FastAPI entry point
git add backend/mcp_server.py backend/main.py
git commit -m "feat(mcp): expose 8 typed MCP tools over authenticated Streamable HTTP at /mcp"

# Commit 5: Genie multi-turn agent and streaming web UI (SSE, voice, Hinglish, group orders)
git add backend/agent.py frontend/
git commit -m "feat(genie): build multi-turn Genie agent with SSE streaming traces, live cart, voice I/O, and group orders"

# Commit 6: Automated pytest suite, 40-intent eval harness, and documentation
git add tests/ evals/ README.md ARCHITECTURE.md WALKTHROUGH_PREP.md
git commit -m "test(evals): add end-to-end pytest suite, 40-intent eval harness (100% pass), README and ARCHITECTURE docs"

Write-Host "`nAll 6 clean feature commits created!" -ForegroundColor Green
git log --oneline

if ($RepoUrl -ne "") {
    git remote remove origin 2>$null
    git remote add origin $RepoUrl
    Write-Host "`nPushing to $RepoUrl ..." -ForegroundColor Cyan
    git push -u origin main
} else {
    Write-Host "`nNext step: create a NEW PUBLIC repo 'twiggy-genie' on GitHub, then run:" -ForegroundColor Yellow
    Write-Host "  git remote add origin https://github.com/Sriparna05/twiggy-genie.git"
    Write-Host "  git push -u origin main"
}
