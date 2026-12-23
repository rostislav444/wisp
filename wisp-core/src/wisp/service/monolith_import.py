"""Per-service import isolation для monolith-режиму.

Проблема: кожен сервіс — самодостатній «app-as-root» (немає __init__.py у корені),
його код імпортує СВОЇ підпакети голими іменами: `from services.X`, `from models.Y`,
`from settings...`. У distributed це коректно — корінь sys.path = каталог сервіса.
Але в monolith 25 сервісів в одному інтерпретаторі мають однакові top-level імена
(`services`/`models`/...), і sys.modules кешує ПЕРШИЙ → решта ламається, а 204
ЛІНИВИХ імпорти (у тілі workflow/handler) виконуються в runtime, коли sys.path
вже не той сервіс.

Рішення: meta_path-finder, який для цих імен дивиться на АКТИВНИЙ сервіс
(contextvar, який виставляє ASGI-middleware на кожен запит) і вантажить модуль
з каталогу саме цього сервіса, кешуючи під унікальним ключем `<svc>::<module>`.
Код сервісів НЕ змінюється; у distributed finder неактивний (activate() не
викликається) → нуль впливу.

🪤 `_active_service` (contextvar) сам по собі per-task/async-safe — але голі
імена (`sys.modules["models"]` тощо) ЦЕ НЕ РЯТУЄ: `activate()`/`reset()`/
`clear_bare_owned()` пишуть у ГЛОБАЛЬНИЙ, процес-загальний `sys.modules`, а не
в щось per-task. Під час `await` усередині активної секції (будь-який
`async def` handler, що робить I/O — рівно так улаштований і
`_ActivateServiceMiddleware`, і `AsyncWorkflowRunner._execute_job`) інша
task може виконати `activate(B)`→...→`reset()` і стерти/підмінити голі імена
під ногами в першої, поки та ще "логічно активна" для A. Виправлено тут
(2026-08) ТІЛЬКИ повторний `exec` закешованого модуля (гонка з
`InvalidRequestError: Table ... already defined for this MetaData instance`,
див. коментар у `_MonolithFinder.find_spec`) — САМЕ ЦЕ трапляється «на
першому виклику після старту», бо це перший раз, коли лінивий імпорт
натрапляє на порожній bare-слот. Питання cross-service leakage (task A під
awaitом отримує B-шний об'єкт модуля замість свого) — ОКРЕМА, ще не закрита
гонка того самого класу; для повного усунення потрібна серіалізація вікна
activate→handler-body→reset (лок або перехід від голих імен до інжекції
модуля напряму в handler, а не через sys.modules).
"""

from __future__ import annotations

import contextvars
import importlib.abc
import importlib.util
import sys
from pathlib import Path

# name -> Path каталогу сервіса (корінь його sys.path-простору)
_SERVICE_DIRS: dict[str, Path] = {}

# name -> set top-level owned-імен (обчислюється з ФС кожного сервіса при реєстрації).
# НЕ хардкодимо список: кожен сервіс може мати свої top-level пакети (models,
# services, settings, plumbing, country_packs, ...). Owned = усе, що лежить у
# корені каталогу сервіса як <name>.py або <name>/.
_OWNED_BY_SERVICE: dict[str, set[str]] = {}

# стандартні бібліотеки / встановлені пакети НІКОЛИ не перехоплюємо, навіть якщо
# збіглося ім'я (захист від випадкового затінення).
_NEVER = {
    "supergraph", "fastapi", "sqlalchemy", "pydantic", "httpx", "redis",
    "alembic", "uvicorn", "starlette", "asyncio", "os", "sys", "json",
}

# який сервіс зараз «активний» (виставляє middleware per-request/task)
_active_service: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "active_service", default=None
)


def register_service_dir(name: str, service_dir: Path) -> None:
    d = Path(service_dir)
    _SERVICE_DIRS[name] = d
    # owned top-level імена = усі .py та пакети в корені каталогу сервіса
    owned = set()
    for child in d.iterdir():
        if child.name.startswith((".", "_")):
            continue
        if child.is_dir() and (child / "__init__.py").exists():
            owned.add(child.name)
        elif child.suffix == ".py":
            owned.add(child.stem)
    owned -= _NEVER
    owned.discard("main")  # main вантажиться явно loader'ом, не через hook
    _OWNED_BY_SERVICE[name] = owned


def activate(name: str):
    """Активувати сервіс: відновити ВСІ його закешовані owned-модулі під голими
    іменами (щоб Python не перевантажував підмодулі), повернути token.

    Ключ до коректності: підмодуль `models.models_shadow` перевизначив би таблицю
    в metadata при повторному exec. Тому ми не даємо Python вантажити його заново
    — кладемо готовий об'єкт із per-service кешу `__svc_<name>__.*` у голе ім'я.
    """
    token = _active_service.set(name)
    prefix = f"__svc_{name}__."
    for key, module in list(sys.modules.items()):
        if key.startswith(prefix):
            bare = key[len(prefix):]
            sys.modules[bare] = module
    return token


def reset(token) -> None:
    # Прибираємо голі owned-імена поточного знімка — наступна activate() покладе
    # набір потрібного сервіса. Per-service копії (__svc_*) лишаються.
    _clear_bare_owned_snapshot()
    _active_service.reset(token)
    # Після reset активним міг стати зовнішній сервіс (вкладеність) — відновимо
    # його знімок, щоб його код продовжив бачити свої модулі.
    outer = _active_service.get()
    if outer is not None:
        prefix = f"__svc_{outer}__."
        for key, module in list(sys.modules.items()):
            if key.startswith(prefix):
                sys.modules[key[len(prefix):]] = module


def _clear_bare_owned_snapshot() -> None:
    all_owned: set[str] = set()
    for owned in _OWNED_BY_SERVICE.values():
        all_owned |= owned
    for name in list(sys.modules):
        if name.split(".", 1)[0] in all_owned:
            del sys.modules[name]


def current_service() -> str | None:
    return _active_service.get()


def _owned_root(modname: str, svc: str) -> str | None:
    """`services.country_pack_loader` -> `services`, якщо це owned-корінь СЕРВІСА svc."""
    root = modname.split(".", 1)[0]
    owned = _OWNED_BY_SERVICE.get(svc, set())
    return root if root in owned else None


class _MonolithFinder(importlib.abc.MetaPathFinder):
    """Резолвить owned-імена активного сервіса в його каталог.

    Кожен owned-модуль після завантаження кешується І під голим іменем (щоб
    sub-imports під час завантаження працювали), І під per-service ключем
    `__svc_<name>__.<module>` (щоб зберегти його при очищенні між сервісами).
    Очищення голих імен між сервісами робить loader (clear_bare_owned) — після
    повного завантаження одного сервіса й перед наступним. У runtime голих імен
    нема → кожен лінивий `from models import X` резолвиться за активним сервісом.
    """

    def find_spec(self, fullname, path=None, target=None):
        svc = _active_service.get()
        if svc is None or svc not in _SERVICE_DIRS:
            return None
        if _owned_root(fullname, svc) is None:
            return None

        cache_key = f"__svc_{svc}__.{fullname}"
        cached = sys.modules.get(cache_key)
        if cached is not None:
            # 🪤 НЕ писати `sys.modules[fullname] = cached` тут (до return).
            # CPython'ів `_bootstrap._find_spec` (обгортка навколо meta_path)
            # після виклику finder.find_spec() сам перевіряє
            # `name in sys.modules` — і якщо так (а це стає True рівно
            # ЦИМ присвоєнням, побічним ефектом усередині нашого ж виклику),
            # він ВИКИДАЄ спек, який ми щойно повернули, і замість нього бере
            # `sys.modules[name].__spec__` (importlib/_bootstrap.py:1080-1094,
            # коментар «parent import may have already imported this»).
            # А `__spec__` кешованого модуля назавжди лишився від ПЕРШОГО,
            # справжнього диск-завантаження — тобто `_CachingLoader`, не
            # `_NullLoader`. Результат: `_load_unlocked` виконує
            # `_CachingLoader.exec_module` ЗАНОВО (повторний `exec` пакета з
            # диска) — це і є першопричина «Table 'X' is already defined for
            # this MetaData instance» під конкурентним asyncio (одна task
            # активувала/скинула ІНШИЙ сервіс, поки ця чекала на await, і бач
            # це відбувається саме на ПЕРШОМУ лінивому імпорті після старту).
            # Правильне місце для запису голого імені — `_NullLoader.
            # create_module`, який CPython сам викликає з `_load_unlocked`
            # (module_from_spec → sys.modules[spec.name]=module ПЕРЕД
            # exec_module, п.683 _bootstrap.py) — тоді `is_reload` перевірка
            # найвищого рівня ще не встигає збрехати. Побічно це й «лікує»
            # module.__spec__ кешованого модуля назад на _NullLoader (692:
            # module.__spec__ = spec) — наступного разу навіть якщо хтось
            # УДАРИТЬ у цей самий стан, підставиться вже безпечний loader.
            return importlib.util.spec_from_loader(fullname, _NullLoader(cached))

        rel = fullname.replace(".", "/")
        base = _SERVICE_DIRS[svc]
        candidates = [base / f"{rel}.py", base / rel / "__init__.py"]
        for filepath in candidates:
            if filepath.exists():
                is_pkg = filepath.name == "__init__.py"
                spec = importlib.util.spec_from_file_location(
                    fullname,
                    str(filepath),
                    submodule_search_locations=[str(filepath.parent)] if is_pkg else None,
                )
                spec.loader = _CachingLoader(spec.loader, cache_key)
                return spec
        return None


class _CachingLoader(importlib.abc.Loader):
    """Стандартний file-loader + дзеркалить модуль під per-service ключем."""

    def __init__(self, inner, cache_key):
        self._inner = inner
        self._cache_key = cache_key

    def create_module(self, spec):
        return self._inner.create_module(spec)

    def exec_module(self, module):
        self._inner.exec_module(module)
        sys.modules[self._cache_key] = module


class _NullLoader(importlib.abc.Loader):
    """Модуль уже готовий (взятий з per-service кешу) — нічого не виконуємо."""

    def __init__(self, target):
        self._target = target

    def create_module(self, spec):
        return self._target

    def exec_module(self, module):
        pass


def clear_bare_owned() -> None:
    """Прибрати голі owned-імена (`models`/`services`/...) із sys.modules.

    Викликається loader'ом ПІСЛЯ повного завантаження одного сервіса, щоб
    наступний сервіс не успадкував чужі пакети. Per-service копії
    (`__svc_<name>__.*`) лишаються — вони тримають класи/mappers живими.
    """
    all_owned: set[str] = set()
    for owned in _OWNED_BY_SERVICE.values():
        all_owned |= owned
    for name in list(sys.modules):
        root = name.split(".", 1)[0]
        if root in all_owned:
            del sys.modules[name]


_finder_installed = False


def install() -> None:
    """Поставити finder у sys.meta_path (ідемпотентно). Викликається monolith-loader'ом."""
    global _finder_installed
    if _finder_installed:
        return
    sys.meta_path.insert(0, _MonolithFinder())
    _finder_installed = True
