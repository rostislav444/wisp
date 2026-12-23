"""ВІДМОВА ≠ ПОЛОМКА — контракт `WorkflowResult.error_kind`.

Чому це окремий тест-файл, а не рядок у наявному: доти обидві події лягали в
`error_kind="exception"`, і наслідок був не косметичний. У логах кожне «не
знайдено» друкувало повний стек, тож СПРАВЖНЄ падіння в них тонуло; зовні все
віддавало HTTP 200, тож жоден монітор не бачив, що сервіс ламається. Саме через
це баг невірної арності (`_period_type() takes 1 positional argument but 2 were
given`) прожив до першого живого кліку бухгалтера.

Тут фіксується розрізнення, щоб воно не з'їхало назад:

  ValueError            → "refused"    (домен сказав «ні», HTTP 200)
  будь-що інше          → "exception"  (це БАГ, HTTP 5xx)
  pydantic ValidationError усередині execute() → теж БАГ, попри те що
  формально це підклас ValueError.
"""

from __future__ import annotations

import logging

import pytest
from pydantic import BaseModel, ValidationError

from supergraph.workflows.base import Workflow


class _Session:
    """Мінімальна сесія: воркфлоу лише комітить або відкочує."""

    def __init__(self) -> None:
        self.committed = False
        self.rolled_back = False

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True


class _Model(BaseModel):
    value: int


def _wf(exc: Exception | None, *, name: str = "test.wf") -> Workflow:
    class _W(Workflow):
        pass

    _W.name = name

    async def execute(self, input, session):  # noqa: ANN001, ARG001
        if exc is not None:
            raise exc
        return {"ok": True}

    _W.execute = execute
    return _W()


@pytest.mark.asyncio
async def test_value_error_is_a_refusal_not_a_crash():
    """Доменна відмова — очікувана відповідь, а не поломка."""
    session = _Session()
    result = await _wf(ValueError("Строк уже закритий")).run({}, session)

    assert result.success is False
    assert result.error_kind == "refused"
    assert result.error == "Строк уже закритий"
    assert session.rolled_back is True, "відмова теж має відкотити транзакцію"


@pytest.mark.asyncio
async def test_subclass_of_value_error_is_still_a_refusal():
    """`MissingFormFields(ValueError)` та подібні — теж відмова."""

    class MissingFormFields(ValueError):
        pass

    result = await _wf(MissingFormFields("не заповнено HKVED")).run({}, _Session())
    assert result.error_kind == "refused"


@pytest.mark.asyncio
async def test_type_error_is_a_crash():
    """🪤 Саме цей клас бага й ховався: невірна арність після рефакторингу."""
    session = _Session()
    result = await _wf(
        TypeError("_period_type() takes 1 positional argument but 2 were given")
    ).run({}, session)

    assert result.success is False
    assert result.error_kind == "exception"
    assert session.rolled_back is True


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [
    KeyError("company_id"),
    AttributeError("'NoneType' object has no attribute 'id'"),
    RuntimeError("gateway недоступний"),
])
async def test_unexpected_errors_are_crashes(exc):
    result = await _wf(exc).run({}, _Session())
    assert result.error_kind == "exception"


@pytest.mark.asyncio
async def test_pydantic_validation_error_inside_execute_is_a_crash():
    """🪤 `ValidationError` — підклас `ValueError`, але це НЕ відмова.

    Якщо схема впала ВСЕРЕДИНІ `execute`, це наш баг, і ховати його під
    «домен сказав ні» означало б повернути рівно ту сліпоту, від якої йдемо.
    """
    try:
        _Model.model_validate({"value": "не число"})
    except ValidationError as e:
        exc = e

    result = await _wf(exc).run({}, _Session())
    assert result.error_kind == "exception"


@pytest.mark.asyncio
async def test_refusal_does_not_spam_the_log_with_a_stack_trace(caplog):
    """Стек друкується лише для ПОЛОМКИ — інакше в ньому тоне справжнє падіння."""
    with caplog.at_level(logging.WARNING):
        await _wf(ValueError("посилання протухло"), name="a.refuse").run({}, _Session())
    refusal = [r for r in caplog.records if "a.refuse" in r.getMessage()]
    assert refusal and all(r.levelno == logging.WARNING for r in refusal)
    assert all(r.exc_info is None for r in refusal), "відмова не має друкувати стек"

    caplog.clear()
    with caplog.at_level(logging.ERROR):
        await _wf(TypeError("boom"), name="b.crash").run({}, _Session())
    crash = [r for r in caplog.records if "b.crash" in r.getMessage()]
    assert crash and any(r.exc_info is not None for r in crash), (
        "поломка МУСИТЬ нести стек — інакше її не знайти в логу"
    )
