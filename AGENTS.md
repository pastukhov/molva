Для изменений проекта применяй [tbd-semver-governance](https://github.com/pastukhov/tbd-semver-governance). Скрипты install_git_hooks, validate_conventional_commit и enforce_github_branch_protection взяты оттуда.
Перед работой установи hooks и запусти scripts/enforce_github_branch_protection.sh --check verify для GitHub. Только main долгоживущая. Ветка от актуального origin/main, Conventional Commits, PR, зелёный verify, squash с заголовком PR и сохранением breaking footer, удаление ветки. Проверь тег и публикацию архива. feat → minor, fix → patch, ! или BREAKING CHANGE → major, остальное без релиза.
При изменении формата обнови пример и негативные проверки. Не публикуй данные исследований. Для запуска интервью следуй SKILL.md.

Для CLI запускай uv run --locked python -m unittest discover -s tests. Синхронизируй версию пакета с будущим тегом релиза.
