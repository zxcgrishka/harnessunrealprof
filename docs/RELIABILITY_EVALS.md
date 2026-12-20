# Сквозная проверка надёжности

Release gate `live_suite_definition` проверяет только описание набора. Поле `model_inference_tested`
остаётся false, пока независимая проверка записанных доказательств не подтвердит модель, Editor,
изменения, восстановление, игровой процесс и повторное открытие карты.

Для полного прогона через release gates используйте новый каталог проекта и явно выбранный endpoint.

```powershell
python scripts/check_release.py --live-disposable .build/release-live-001 --graph-plugin-package PATH_TO_PLUGIN_PACKAGE --play-fixture-project PATH_TO_FIXTURE_PROJECT --endpoint http://127.0.0.1:1234/v1 --model MODEL_ID --output Saved/HarnessReadiness/release.json
```

Этот режим запускает `run_agent_evals.py` с `--reopen`, затем обязательно проверяет полученный отчёт
через `validate_release_evidence.py`. Ошибка исполнения или отсутствие любого обязательного вида
доказательств завершает release gate с ошибкой. Существующий каталог проекта не принимается.
По умолчанию release gates выполняют проверки host без вызовов модели и Editor.

Набор `evals/reliability-tasks.json` содержит три пользовательские задачи. Независимые проверки читают фактическое состояние Unreal после ответа агента.

- Поиск заранее созданного актора проверяет точную метку и положение. Агент работает в режиме чтения.
- Создание куба проверяет метку, меш, тег, положение и масштаб в одной записи актора.
- Создание Blueprint проверяет родительский класс, компонент `Body`, его положение, состояние компиляции и наличие пакета на диске. С `--reopen` эти же проверки повторяются в новом процессе Unreal после остановки тестового Editor.

Сначала проверьте набор без запуска Unreal и модели.

```powershell
python scripts/run_agent_evals.py --suite evals/reliability-tasks.json --validate-only
```

Для живого прогона нужен работающий OpenAI-compatible endpoint и собранный пакет `UnrealCodexGraph` для установленного Unreal 5.8. Укажите доступную модель, каталог пакета и новый каталог тестового проекта.

```powershell
python scripts/run_agent_evals.py --suite evals/reliability-tasks.json --disposable .build/reliability-run-001 --graph-plugin-package PATH_TO_PLUGIN_PACKAGE --endpoint http://127.0.0.1:1234/v1 --model MODEL_ID --task-timeout 900 --llm-timeout 300 --max-steps 8 --reopen --output Saved/HarnessReadiness/reliability-live.json
```

`--disposable` создаёт проект в новом каталоге, запускает скрытый Editor и завершает свой процесс при выходе. Существующий каталог приводит к ошибке. Исходный тестовый проект, ассеты и журналы остаются доступны после проверки. `--editor-cmd` позволяет выбрать `UnrealEditor-Cmd` явно. Исполняемый файл `UnrealEditor` для живой части берётся из того же каталога.

Каждый case использует отдельные путь ассетов и метки акторов. Отчёт обновляется после каждой задачи и содержит `golden_results` с фактическими ответами Unreal, результаты независимых проверок, `model_requests`, `format_fallbacks`, `correction_retries`, `model_errors`, `recovery_attempts`, `stop_reason` и длительность. Для Blueprint поле `reopen` хранит результат чтения из нового процесса. Успех при повторном открытии входит в итоговый результат запуска.

При запуске с `--reopen` задача, ожидающая повторного открытия, получает статус `PENDING` в консоли и `reopen.status = "pending"` в JSON. В этот момент она ещё не входит в число успешных задач и не останавливает прогон с `--fail-fast`. После каждой проверки в новом процессе отчёт обновляется.

Если ответ Unreal остаётся неподтверждённым, прогон останавливается и сохраняет pending-запрос. Новые задачи в этом проекте можно запускать после проверки его состояния.

Успешный `--validate-only` подтверждает структуру набора. Живое выполнение и чтение после повторного открытия отражаются отдельными полями отчёта. Параметры `--case` и `--trials` позволяют повторить отдельную задачу с новой изолированной областью.
