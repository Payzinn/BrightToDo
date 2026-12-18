from fastapi import Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ValidationError
from starlette.datastructures import FormData

from app.core.templating import templates
from app.modules.auth.csrf import (
    create_csrf_value,
    get_request_csrf_scope,
    get_valid_csrf_value,
    is_valid_csrf_submission,
    set_csrf_cookie,
)
from app.modules.companies.exceptions import CompanyError, PermissionDeniedError

ModelT = type[BaseModel]


async def read_form(
    request: Request,
    *,
    max_fields: int = 100,
    max_part_size: int = 65536,
) -> FormData:
    return await request.form(
        max_files=0,
        max_fields=max_fields,
        max_part_size=max_part_size,
    )


def form_string(form: FormData, name: str) -> str:
    value = form.get(name)
    return value if isinstance(value, str) else ""


def form_string_list(form: FormData, name: str) -> list[str]:
    return [value for value in form.getlist(name) if isinstance(value, str)]


def validate_model(model: ModelT, values: dict[str, object]):
    try:
        return model.model_validate(values)
    except ValidationError as error:
        message = str(error.errors()[0].get("msg", "Некорректные данные"))
        raise CompanyError(message.removeprefix("Value error, "), status_code=400) from error


def require_form_csrf(request: Request, form: FormData) -> None:
    if not is_valid_csrf_submission(request, form.get("csrf_token")):
        raise PermissionDeniedError(
            "Недействительный CSRF-токен. Обновите страницу и попробуйте снова."
        )


def render_page(
    request: Request,
    template_name: str,
    *,
    context: dict[str, object] | None = None,
    status_code: int = 200,
) -> Response:
    csrf_value = get_valid_csrf_value(request)
    is_new_csrf = csrf_value is None
    if csrf_value is None:
        csrf_value = create_csrf_value(get_request_csrf_scope(request))
    page_context: dict[str, object] = {"csrf_token": csrf_value}
    if context:
        page_context.update(context)
    response = templates.TemplateResponse(
        request=request,
        name=template_name,
        context=page_context,
        status_code=status_code,
    )
    if is_new_csrf:
        set_csrf_cookie(response, csrf_value)
    response.headers["Cache-Control"] = "no-store"
    return response


def redirect(url: str, *, csrf_value: str | None = None) -> RedirectResponse:
    response = RedirectResponse(url=url, status_code=303)
    response.headers["Cache-Control"] = "no-store"
    if csrf_value is not None:
        set_csrf_cookie(response, csrf_value)
    return response
