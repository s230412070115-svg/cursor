"""Steamgift v2 — удобная обработка Steam Gift заказов для FunPay Cardinal."""

from __future__ import annotations

import html
import json
import math
import uuid
import logging
import os
import re
import threading
import time
from datetime import datetime
from typing import Any

import requests
from bs4 import BeautifulSoup

from cardinal import Cardinal
from FunPayAPI import types as fp_types
from FunPayAPI.updater.events import NewMessageEvent, NewOrderEvent
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

NAME = "Steamgift"
VERSION = "3.0.1"
DESCRIPTION = "Steam Gift заказы: проверка профиля, статусы и удобное меню Telegram."
CREDITS = "margaret_davis13"
UUID = "b57a9db8-6ee4-4aaa-bd71-c62557ff9aa1"
SETTINGS_PAGE = False
BIND_TO_DELETE = None

LOGGER = logging.getLogger("FPC.Steamgift")
DATA_DIR = os.path.join("storage", "plugins")
CONFIG_PATH = os.path.join(DATA_DIR, "steamgift_config.json")
STATE_PATH = os.path.join(DATA_DIR, "steamgift_state.json")
LOCK = threading.RLock()
CARDINAL: Cardinal | None = None
TG_HANDLERS_REGISTERED = False
SEEN_EVENTS: dict[str, float] = {}
TEMP_CATALOG: dict[int, dict[str, Any]] = {}
API_MONITOR_STARTED = False

DEFAULT_INSTRUCTION = (
    "🎁 Спасибо за покупку!\n\n"
    "Чтобы получить подарок, отправьте ссылку на ваш Steam-профиль в формате:\n"
    "https://steamcommunity.com/profiles/xxxxxxxxxxxxxxxxx\n\n"
    "После отправки ссылки внимательно проверьте её и подтвердите правильность. "
    "Затем следуйте дальнейшим инструкциям бота."
)

DEFAULT_CONFIG = {
    "enabled": True,
    "lots": {
        "73958261": {"name": "Steam Gift", "enabled": True}
    },
    "instruction": DEFAULT_INSTRUCTION,
}

STEAM_PROFILE_RE = re.compile(
    r"https?://(?:www\.)?steamcommunity\.com/profiles/(\d{5,25})(?:/)?",
    re.IGNORECASE,
)
OFFER_ID_PATTERNS = (
    re.compile(r"offer\?id=(\d+)", re.IGNORECASE),
    re.compile(r"data-offer(?:-id)?=[\"'](\d+)[\"']", re.IGNORECASE),
    re.compile(r"(?:offer_id|lot_id)[\"'=:\s]+(\d+)", re.IGNORECASE),
)


def _clone(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False))


def _atomic_save(path: str, data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
    os.replace(temp, path)


def _load_json(path: str, default: dict[str, Any]) -> dict[str, Any]:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not os.path.exists(path):
        value = _clone(default)
        _atomic_save(path, value)
        return value
    try:
        with open(path, "r", encoding="utf-8") as file:
            value = json.load(file)
        return value if isinstance(value, dict) else _clone(default)
    except Exception:
        LOGGER.exception("Не удалось прочитать %s", path)
        return _clone(default)


def _migrate_config(config: dict[str, Any]) -> dict[str, Any]:
    """Обновляет конфиг v1 без потери добавленных ID и текста."""
    if "lots" not in config:
        ids = config.get("lot_ids", [73958261])
        config["lots"] = {
            str(value): {"name": "Steam Gift", "enabled": True}
            for value in ids if str(value).isdigit()
        }
    if "instruction" not in config:
        old = config.get("instructions") or []
        config["instruction"] = old[0] if old else DEFAULT_INSTRUCTION
    config.setdefault("enabled", True)
    api = config.setdefault("api", {})
    api.setdefault("base_url", "https://api.steamgifts.ru/partner/api/v1")
    api.setdefault("token", "")
    api.setdefault("test_mode", True)
    api.setdefault("profit_percent", 10.0)
    api.setdefault("poll_interval", 15)
    config.setdefault("sections", {})
    return config


CONFIG = _migrate_config(_load_json(CONFIG_PATH, DEFAULT_CONFIG))
STATE = _load_json(STATE_PATH, {"orders": {}, "chats": {}, "stats": {}})
STATE.setdefault("orders", {})
STATE.setdefault("chats", {})
STATE.setdefault("stats", {"completed": 0, "deleted": 0, "refunded": 0})
_atomic_save(CONFIG_PATH, CONFIG)
_atomic_save(STATE_PATH, STATE)


def _save_config() -> None:
    with LOCK:
        _atomic_save(CONFIG_PATH, CONFIG)


def _save_state() -> None:
    with LOCK:
        _atomic_save(STATE_PATH, STATE)


def _date_text(value: Any = None) -> str:
    if isinstance(value, datetime):
        return value.strftime("%d.%m.%Y в %H:%M")
    return datetime.now().strftime("%d.%m.%Y в %H:%M")


def _send_funpay(chat_id: int | str | None, text: str, chat_name: str | None = None) -> None:
    if CARDINAL is None or chat_id is None:
        return
    try:
        CARDINAL.send_message(chat_id, text, chat_name)
    except TypeError:
        CARDINAL.send_message(chat_id, text)
    except Exception:
        LOGGER.exception("Ошибка отправки сообщения в чат %s", chat_id)


def _get_lot_id(event: NewOrderEvent) -> int | None:
    for obj in (event, event.order):
        for attr in ("lot_id", "offer_id"):
            value = getattr(obj, attr, None)
            if value:
                try:
                    return int(value)
                except (TypeError, ValueError):
                    pass
    source = " ".join(str(getattr(event.order, attr, "") or "") for attr in ("html", "description"))
    for pattern in OFFER_ID_PATTERNS:
        match = pattern.search(source)
        if match:
            return int(match.group(1))
    return None


def _lot_id_from_full_order(order_id: str) -> int | None:
    """Фолбэк: запрашивает страницу заказа, где всегда есть ссылка на лот."""
    if CARDINAL is None:
        return None
    try:
        order = CARDINAL.account.get_order(order_id)
    except Exception:
        LOGGER.debug("Не удалось загрузить полный заказ %s", order_id, exc_info=True)
        return None
    for attr in ("lot_id", "offer_id"):
        value = getattr(order, attr, None)
        if value:
            try:
                return int(value)
            except (TypeError, ValueError):
                pass
    source = str(getattr(order, "html", "") or "")
    for pattern in OFFER_ID_PATTERNS:
        match = pattern.search(source)
        if match:
            return int(match.group(1))
    return None


def _find_lot_by_name(description: str) -> tuple[str | None, dict[str, Any] | None]:
    """Фолбэк: ищет настроенный лот по совпадению названия с описанием заказа."""
    text = (description or "").casefold()
    if not text:
        return None, None
    best_id, best_lot, best_len = None, None, 0
    for lot_id, lot in CONFIG.get("lots", {}).items():
        name = str(lot.get("name", "")).casefold().strip()
        if len(name) >= 4 and name in text and len(name) > best_len:
            best_id, best_lot, best_len = lot_id, lot, len(name)
    return best_id, best_lot


def _normalize_steam_url(text: str) -> str | None:
    # FunPay/Cardinal иногда оборачивает ссылку в Markdown или добавляет служебный текст.
    # Поэтому ищем Steam URL внутри сообщения, а не требуем полного совпадения строки.
    match = STEAM_PROFILE_RE.search(text or "")
    return "https://steamcommunity.com/profiles/" + match.group(1) if match else None



REGION_LABELS = {
    "RU": ("РФ", "RU"), "CIS": ("СНГ", "CIS"), "KZ": ("КЗ", "KZ"),
    "TR": ("ТУР", "TR"), "EU": ("EU", "EU"), "UA": ("УКР", "UA"),
    "GLOBAL": ("ВЕСЬ МИР", "GLOBAL"), "GB": ("ВЕЛИКОБРИТАНИЯ", "GB"),
}


def _api_cfg() -> dict[str, Any]:
    return CONFIG.setdefault("api", {})


def _api_headers(post: bool = False) -> dict[str, str]:
    token = str(_api_cfg().get("token", "")).strip()
    if not token:
        raise RuntimeError("API-токен STEAMGIFTS не настроен")
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
    if post:
        headers.update({"Content-Type": "application/json", "Idempotency-Key": str(uuid.uuid4())})
    return headers


def _api_request(method: str, endpoint: str, *, params: dict | None = None,
                 body: dict | None = None, timeout: int = 25) -> dict[str, Any]:
    url = str(_api_cfg().get("base_url", "")).rstrip("/") + "/" + endpoint.lstrip("/")
    response = requests.request(method, url, headers=_api_headers(method.upper() == "POST"),
                                params=params, json=body, timeout=timeout)
    try:
        data = response.json()
    except Exception:
        raise RuntimeError(f"STEAMGIFTS вернул HTTP {response.status_code} без JSON")
    if response.status_code >= 400:
        message = data.get("message") or data.get("error") or data.get("error_text") or str(data)
        raise RuntimeError(f"STEAMGIFTS HTTP {response.status_code}: {message}")
    return data


def _api_balance() -> dict[str, Any]:
    return _api_request("GET", "balance")


def _api_products(search: str, limit: int = 20) -> list[dict[str, Any]]:
    data = _api_request("GET", "products", params={
        "v": 2, "search": search, "limit": limit, "output_format": "flat", "format": "json"
    })
    if isinstance(data, list):
        return data
    for key in ("products", "items", "data", "result"):
        value = data.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            for nested in ("products", "items"):
                if isinstance(value.get(nested), list):
                    return value[nested]
    return []


def _api_create_order(mapping: dict[str, Any], steam_url: str) -> dict[str, Any]:
    body: dict[str, Any] = {"region": mapping["region"], "steam_link": steam_url}
    if mapping.get("bundle_id"):
        body["bundle_id"] = int(mapping["bundle_id"])
    else:
        body["package_id"] = int(mapping["package_id"])
    if _api_cfg().get("test_mode", True):
        body["test_mode"] = True
    return _api_request("POST", "orders", body=body)


def _api_get_order(api_order_id: int | str) -> dict[str, Any]:
    return _api_request("GET", "orders", params={"order_id": api_order_id, "naming": "snake_case"})


def _reward_percent(price: float, product: dict[str, Any]) -> float:
    direct = product.get("partner_percent")
    if direct is not None:
        try:
            return float(direct)
        except (TypeError, ValueError):
            pass
    if price <= 200: return 5.0
    if price <= 2000: return 3.0
    if price <= 4000: return 2.0
    if price <= 7000: return 1.5
    if price <= 10000: return 1.0
    return 0.25


def _calculate_price(purchase_price: float, product: dict[str, Any]) -> dict[str, float]:
    reward = _reward_percent(purchase_price, product)
    cost = purchase_price * (1 - reward / 100)
    profit_percent = float(_api_cfg().get("profit_percent", 10))
    lot_price = math.ceil(cost * (1 + profit_percent / 100))
    buyer_price = math.ceil(lot_price * 1.097)
    return {"purchase": purchase_price, "reward": reward, "cost": cost,
            "lot": float(lot_price), "buyer": float(buyer_price),
            "profit": float(lot_price - cost)}


def _is_dlc(product: dict[str, Any]) -> bool:
    name = str(product.get("name") or product.get("title") or "").casefold()
    markers = (" dlc", "pack", "season pass", "soundtrack", "expansion", "add-on", "weapon", "armament")
    return any(marker in name for marker in markers)


def _lot_texts(product: dict[str, Any], region: str) -> dict[str, str]:
    name_en = str(product.get("name") or product.get("title") or "Steam Gift").strip()
    name_ru = str(product.get("name_ru") or product.get("title_ru") or name_en).strip()
    ru_region, en_region = REGION_LABELS.get(region, (region, region))
    title_ru = f"💎【STEAM】🔷【{name_ru.upper()} В ПОДАРОК】💎【ГАРАНТИЯ】🔷【ТОЛЬКО {ru_region}】"
    title_en = f"💎【STEAM】🔷【{name_en.upper()} AS A GIFT】💎【GUARANTEE】🔷【{en_region} ONLY】"
    dlc = _is_dlc(product)
    subject_ru = "дополнение" if dlc else "игру"
    subject_en = "DLC" if dlc else "game"
    warning_ru = "\n\n⚠️ Для использования дополнения на аккаунте должна быть основная игра" if dlc else ""
    warning_en = "\n\n⚠️ This is DLC, not the base game. You must own the base game on Steam" if dlc else ""
    desc_ru = f"""🔷 Предлагаю {name_ru} в подарок на ваш Steam-аккаунт
🔷 {subject_ru.capitalize()} навсегда останется на вашем аккаунте
🔷 Гарантия получения — 100%{warning_ru}

💎 Почему стоит купить у меня:

🔹 Выгодная цена
🔹 Надёжный продавец с высоким рейтингом
🔹 Гарантия получения товара
🔹 Подробная инструкция на каждом этапе
🔹 Автоматическое отслеживание заказа

➖➖➖➖➖➖➖➖➖➖

💎 Как получить товар:

🔷 После покупки отправьте ссылку на свой Steam-профиль
🔷 Проверьте ссылку и подтвердите её
🔷 В течение нескольких минут вам поступит заявка в друзья от Steam-бота
🔷 Примите заявку и ожидайте отправки подарка
🔷 После получения подтвердите выполнение заказа на FunPay

💎 Не упустите возможность!

🔷 Получите {name_ru} на свой Steam-аккаунт уже сегодня!"""
    desc_en = f"""🔷 Get {name_en} as a gift directly to your Steam account
🔷 The {subject_en} will remain permanently in your Steam library
🔷 100% delivery guarantee{warning_en}

💎 Why should you buy from me?

🔹 Competitive price
🔹 Trusted seller with a high rating
🔹 100% delivery guarantee
🔹 Detailed instructions at every stage
🔹 Automatic order status tracking

➖➖➖➖➖➖➖➖➖➖

💎 How to receive the product:

🔷 After purchasing, send a link to your Steam profile
🔷 Check the profile link and confirm it
🔷 You should receive a friend request from the Steam bot within a few minutes
🔷 Accept the request and wait for your gift
🔷 After receiving it, confirm the order on FunPay

💎 Don’t miss this opportunity!

🔷 Get {name_en} on your Steam account today!"""
    return {"title_ru": title_ru, "title_en": title_en, "desc_ru": desc_ru, "desc_en": desc_en,
            "name_ru": name_ru, "name_en": name_en}


def _available_regions(product: dict[str, Any]) -> list[tuple[str, float]]:
    result = []
    for key, value in product.items():
        if not str(key).upper().startswith("PRICE_") or value in (None, "", 0, "0"):
            continue
        try:
            price = float(value)
        except (TypeError, ValueError):
            continue
        result.append((str(key)[6:].upper(), price))
    return sorted(result)


def _new_lot_form_soup(node_id: int) -> BeautifulSoup:
    """Загружает форму нового лота в старых и новых версиях FunPayAPI."""
    response = CARDINAL.account.method(
        "get", f"lots/offerEdit?node={node_id}", {}, {}, raise_not_200=True
    )
    raw = response.content.decode()
    try:
        payload = response.json()
        if isinstance(payload, dict) and payload.get("html"):
            raw = payload["html"]
    except Exception:
        pass
    try:
        return BeautifulSoup(raw, "lxml")
    except Exception:
        # lxml может отсутствовать в окружении — используем встроенный парсер.
        return BeautifulSoup(raw, "html.parser")


def _get_new_lot_fields(node_id: int, soup: BeautifulSoup) -> Any:
    """Собирает поля нового лота из уже загруженной формы offerEdit.

    Форма скачивается один раз в _create_funpay_lot и переиспользуется здесь и
    в _select_form_values: каждый лишний запрос повышает шанс получить 429 от
    FunPay, из-за чего FunPayAPI засыпает до 30 секунд на попытку.
    """
    form = soup.find("form", class_="form-offer-editor") or soup
    fields: dict[str, Any] = {"active": "", "deactivate_after_sale": ""}
    for element in form.find_all("input"):
        name = element.get("name")
        if not name:
            continue
        if element.get("type") == "checkbox":
            if element.has_attr("checked"):
                fields[name] = "on"
        else:
            fields[name] = element.get("value") or ""
    for element in form.find_all("textarea"):
        if element.get("name"):
            fields[element["name"]] = element.text or ""
    for element in form.find_all("select"):
        name = element.get("name")
        selected = element.find("option", selected=True) or element.find("option")
        if name and selected:
            fields[name] = selected.get("value") or ""
    fields.setdefault("node_id", str(node_id))
    fields.setdefault("offer_id", "0")
    return fp_types.LotFields(0, fields)


def _first_real_option(select: Any) -> Any:
    """Первая опция выпадающего списка с непустым значением (пропуская плейсхолдер)."""
    return next((o for o in select.find_all("option") if (o.get("value") or "").strip()), None)


def _normalize_title(text: str) -> str:
    return re.sub(r"[^0-9a-zа-яё]+", " ", str(text).casefold()).strip()


def _match_option_by_name(select: Any, names: tuple[str, ...]) -> Any | None:
    """Ищет опцию списка (например, «Игра» или «Издание») по названию товара.

    Важно для разделов FunPay, где один список содержит все игры серии:
    без сопоставления плагин брал первую опцию и лот получал не ту версию игры.
    """
    normalized = [_normalize_title(n) for n in names if n and _normalize_title(n)]
    if not normalized:
        return None
    best, best_score = None, 0
    for option in select.find_all("option"):
        if not (option.get("value") or "").strip():
            continue
        label = _normalize_title(option.get_text(" ", strip=True))
        if not label:
            continue
        for name in normalized:
            if label == name:
                score = 1000 + len(label)
            elif label in name or name in label:
                score = 100 + min(len(label), len(name))
            else:
                continue
            if score > best_score:
                best, best_score = option, score
    # Только точное совпадение или вхождение: угадывать наобум опаснее,
    # чем оставить значение по умолчанию.
    return best if best_score >= 100 else None


def _select_form_values(soup: BeautifulSoup, region: str,
                        product_names: tuple[str, ...] = ()) -> dict[str, str]:
    """Определяет значения выпадающих списков FunPay по их видимым подписям."""
    result: dict[str, str] = {}
    wanted = {
        # На FunPay платформа часто подписана кириллицей («ПК»), а не «PC».
        "platform": ("pc", "пк", "steam", "компьютер"),
        "method": ("подар", "gift"),
        "region": tuple(x.casefold() for x in REGION_LABELS.get(region, (region, region))) + (region.casefold(),),
    }
    for select in soup.find_all("select"):
        name = select.get("name")
        if not name:
            continue
        group = select.find_parent(class_="form-group")
        context = (group.get_text(" ", strip=True) if group else "").casefold()
        kind = None
        if any(x in context for x in ("платформ", "platform")): kind = "platform"
        elif any(x in context for x in ("способ получ", "method", "delivery")): kind = "method"
        elif any(x in context for x in ("регион", "region")): kind = "region"
        if not kind:
            # Неизвестный список (например «Игра» или «Издание» в разделах
            # на всю серию игр) — подбираем опцию по названию товара.
            option = _match_option_by_name(select, product_names)
            if option is not None:
                result[name] = option.get("value", "")
            continue
        for option in select.find_all("option"):
            label = option.get_text(" ", strip=True).casefold()
            if any(token and token in label for token in wanted[kind]):
                result[name] = option.get("value", "")
                break
        else:
            # Ни одна опция не подошла по подписи — берём первую реальную,
            # иначе FunPay вернёт «Заполните все поля».
            fallback = _first_real_option(select)
            if fallback is not None:
                result[name] = fallback.get("value", "")
    return result


def _fixes_from_save_error(exc: Exception, form_soup: BeautifulSoup) -> dict[str, str]:
    """Подбирает значения для полей, которые FunPay пометил как незаполненные."""
    errors = getattr(exc, "errors", None)
    if not isinstance(errors, dict):
        return {}
    fixes: dict[str, str] = {}
    for field_name in errors:
        select = form_soup.find("select", attrs={"name": field_name})
        if select is None:
            continue
        option = _first_real_option(select)
        if option is not None:
            fixes[str(field_name)] = option.get("value", "")
    return fixes


def _short_error_text(exc: Exception) -> str:
    """Короткий текст ошибки: полный LotSavingError не влезает в сообщение Telegram."""
    parts = []
    message = getattr(exc, "error_message", None)
    if message:
        parts.append(str(message))
    errors = getattr(exc, "errors", None)
    if isinstance(errors, dict):
        parts.extend(f"{key}: {value}" for key, value in errors.items())
    return ("; ".join(parts) or str(exc))[:700]


def _create_funpay_lot(node_id: int, product: dict[str, Any], region: str, purchase_price: float) -> dict[str, Any]:
    if CARDINAL is None:
        raise RuntimeError("Cardinal не инициализирован")
    started = time.monotonic()
    texts = _lot_texts(product, region)
    pricing = _calculate_price(purchase_price, product)
    before = {str(x.id) for x in CARDINAL.account.get_my_subcategory_lots(node_id)}
    form_soup = _new_lot_form_soup(node_id)
    fields = _get_new_lot_fields(node_id, form_soup)
    fields.title_ru = texts["title_ru"]
    fields.title_en = texts["title_en"]
    fields.description_ru = texts["desc_ru"]
    fields.description_en = texts["desc_en"]
    if hasattr(fields, "payment_msg_ru"):
        fields.payment_msg_ru = ""
    if hasattr(fields, "payment_msg_en"):
        fields.payment_msg_en = ""
    fields.price = pricing["lot"]
    fields.active = True
    if hasattr(fields, "amount"):
        fields.amount = 999
    select_values = _select_form_values(form_soup, region, (texts["name_en"], texts["name_ru"]))
    fields.edit_fields(select_values)
    try:
        CARDINAL.account.save_lot(fields)
    except Exception as exc:
        fixes = _fixes_from_save_error(exc, form_soup)
        if not fixes:
            raise
        LOGGER.warning("FunPay отклонил лот (%s). Заполняю поля %s и пробую ещё раз.",
                       getattr(exc, "error_message", exc), ", ".join(fixes))
        fields.edit_fields(fixes)
        CARDINAL.account.save_lot(fields)
    time.sleep(1)
    lots = CARDINAL.account.get_my_subcategory_lots(node_id)
    created = next((x for x in lots if str(x.id) not in before), None)
    if created is None:
        prefix = texts["title_ru"][:35].casefold()
        created = next((x for x in lots if prefix in str(x.description or "").casefold()), None)
    if created is None:
        raise RuntimeError("Лот сохранён, но его новый ID не удалось определить")

    # FunPay иногда сохраняет новый лот выключенным, игнорируя active=on.
    # Проверяем фактическое состояние и при необходимости включаем повторно.
    activation_warning = ""
    try:
        saved = CARDINAL.account.get_lot_fields(int(created.id))
        if not getattr(saved, "active", True):
            saved.active = True
            CARDINAL.account.save_lot(saved)
            saved = CARDINAL.account.get_lot_fields(int(created.id))
        if not getattr(saved, "active", True):
            activation_warning = (
                "⚠️ FunPay сохранил лот выключенным, и включить его автоматически не удалось.\n"
                "Откройте лот на FunPay и поставьте галочку «Активное» вручную.\n"
                "Если галочка не сохраняется — FunPay ограничивает активацию "
                "(чаще всего: низкий баланс, мало отзывов или лимит на сумму активных предложений)."
            )
            LOGGER.warning("Лот %s создан, но FunPay не позволяет его активировать", created.id)
    except Exception:
        LOGGER.warning("Не удалось проверить активность лота %s", created.id, exc_info=True)

    mapping = {
        "name": texts["name_ru"], "name_en": texts["name_en"], "enabled": True,
        "node_id": node_id, "region": region,
        "package_id": product.get("packageid") or product.get("package_id"),
        "bundle_id": product.get("bundleid") or product.get("bundle_id"),
        "app_id": product.get("appid") or product.get("app_id"),
        "purchase_price": purchase_price, "lot_price": pricing["lot"],
        "buyer_price": pricing["buyer"], "profit": pricing["profit"],
        "partner_percent": pricing["reward"], "api_managed": True,
    }
    CONFIG.setdefault("lots", {})[str(created.id)] = mapping
    CONFIG.setdefault("sections", {}).setdefault(str(node_id), {"query": texts["name_en"]})
    _save_config()
    LOGGER.info("Лот %s создан за %.1f сек.", created.id, time.monotonic() - started)
    return {"lot_id": str(created.id), "mapping": mapping, "pricing": pricing, "texts": texts,
            "elapsed": time.monotonic() - started, "activation_warning": activation_warning}


def _start_api_order(order: dict[str, Any]) -> tuple[bool, str]:
    mapping = CONFIG.get("lots", {}).get(str(order.get("lot_id")), {})
    if not mapping.get("api_managed"):
        return False, ""
    if not _api_cfg().get("token"):
        return False, "API-токен STEAMGIFTS не настроен"
    try:
        data = _api_create_order(mapping, str(order["steam_url"]))
        api_order = data.get("order", data)
        api_order_id = api_order.get("order_id") or api_order.get("orderId")
        with LOCK:
            saved = STATE.get("orders", {}).get(str(order["order_id"]))
            if saved:
                saved["api_order_id"] = api_order_id
                saved["api_status"] = api_order.get("status", "pending")
                saved["status"] = "processing"
                _save_state()
        if _api_cfg().get("test_mode", True):
            return True, "🧪 Тест API успешно пройден. Деньги не списаны, реальная заявка в друзья не отправляется."
        return True, (
            "━━━━━━━━━━━━━━━━━━\n⏳ ЗАКАЗ В ОБРАБОТКЕ\n━━━━━━━━━━━━━━━━━━\n\n"
            f"🧾 Заказ: #{order['order_id']}\n\n"
            "👥 В течение 3 минут вам должна поступить заявка в друзья в Steam.\n\n"
            "✅ Примите её, чтобы Steam-бот смог отправить подарок."
        )
    except Exception as exc:
        LOGGER.exception("Ошибка создания заказа STEAMGIFTS")
        return False, _short_error_text(exc)


def _completion_message(order_id: str) -> str:
    return (
        "━━━━━━━━━━━━━━━━━━\n✅ ЗАКАЗ УСПЕШНО ВЫПОЛНЕН\n━━━━━━━━━━━━━━━━━━\n\n"
        f"🧾 Заказ: #{order_id}\n\n🎁 Подарок успешно отправлен!\n\n"
        "📦 Перейдите в раздел «Покупки» на FunPay и подтвердите выполнение заказа.\n\n"
        "⭐ При желании оставьте отзыв — нам будет очень приятно. Спасибо за покупку! 💙"
    )


def _api_monitor_loop() -> None:
    while True:
        time.sleep(max(10, int(_api_cfg().get("poll_interval", 15))))
        if not _api_cfg().get("token") or _api_cfg().get("test_mode", True):
            continue
        orders = [dict(x) for x in STATE.get("orders", {}).values() if x.get("api_order_id")]
        for order in orders:
            try:
                data = _api_get_order(order["api_order_id"])
                detail = data.get("order", data)
                status = str(detail.get("status", "")).lower()
                order_id = str(order["order_id"])
                if status == "completed":
                    _send_funpay(order["chat_id"], _completion_message(order_id), order.get("chat_name"))
                    _remove_order(order_id, "completed")
                elif status in ("refund", "refunded"):
                    _remove_order(order_id, "refunded")
                    if CARDINAL and CARDINAL.telegram:
                        CARDINAL.telegram.send_notification(f"↩️ Заказ #{html.escape(order_id)} возвращён STEAMGIFTS.")
                elif status == "failed":
                    with LOCK:
                        saved = STATE.get("orders", {}).get(order_id)
                        if saved:
                            saved["api_status"] = "failed"
                            saved["api_error"] = detail.get("error_text") or detail.get("status_text") or "Ошибка доставки"
                            saved["status"] = "confirmed"
                            saved.pop("api_order_id", None)
                            _save_state()
                    if CARDINAL and CARDINAL.telegram:
                        CARDINAL.telegram.send_notification(
                            f"❌ STEAMGIFTS: заказ #{html.escape(order_id)} не выполнен.\n"
                            f"Причина: {html.escape(str(detail.get('error_text') or detail.get('status_text') or 'неизвестно'))}"
                        )
            except Exception:
                LOGGER.debug("Ошибка проверки заказа STEAMGIFTS", exc_info=True)


def start_api_monitor(cardinal: Cardinal, *args: Any) -> None:
    global API_MONITOR_STARTED
    if API_MONITOR_STARTED:
        return
    API_MONITOR_STARTED = True
    threading.Thread(target=_api_monitor_loop, name="SteamgiftApiMonitor", daemon=True).start()


def _api_menu() -> tuple[str, InlineKeyboardMarkup]:
    cfg = _api_cfg()
    token = str(cfg.get("token", ""))
    masked = (token[:4] + "••••" + token[-4:]) if len(token) >= 10 else "не установлен"
    keyboard = InlineKeyboardMarkup(row_width=2)
    keyboard.add(InlineKeyboardButton("🔑 Установить токен", callback_data="steamgift:api_token"),
                 InlineKeyboardButton("🧪 Проверить API", callback_data="steamgift:api_check"))
    keyboard.add(InlineKeyboardButton(
        "🧪 Тестовый режим: ВКЛ" if cfg.get("test_mode", True) else "💳 Реальные покупки: ВКЛ",
        callback_data="steamgift:api_test_toggle"))
    keyboard.add(InlineKeyboardButton("📈 Изменить прибыль", callback_data="steamgift:api_profit"))
    keyboard.add(InlineKeyboardButton("◀️ Главное меню", callback_data="steamgift:menu"))
    text = ("🌐 <b>STEAMGIFTS API</b>\n\n"
            f"🔑 Токен: <code>{html.escape(masked)}</code>\n"
            f"🧪 Тестовый режим: <b>{'включён' if cfg.get('test_mode', True) else 'выключен'}</b>\n"
            f"📈 Прибыль: <b>{float(cfg.get('profit_percent', 10)):g}%</b>")
    return text, keyboard


def _ask_api_token(call: Any) -> None:
    prompt = CARDINAL.telegram.bot.send_message(call.message.chat.id,
        "🔑 Отправьте новый API-токен STEAMGIFTS.\n\nСообщение будет удалено после сохранения.")
    CARDINAL.telegram.bot.register_next_step_handler(prompt, _receive_api_token)


def _receive_api_token(message: Any) -> None:
    if not _authorized(message): return
    token = (message.text or "").strip()
    try: CARDINAL.telegram.bot.delete_message(message.chat.id, message.message_id)
    except Exception: pass
    if len(token) < 20:
        CARDINAL.telegram.bot.send_message(message.chat.id, "❌ Токен выглядит некорректно.", reply_markup=_back_button()); return
    _api_cfg()["token"] = token
    _save_config()
    CARDINAL.telegram.bot.send_message(message.chat.id, "✅ Токен сохранён.", reply_markup=_back_button())


def _ask_profit(call: Any) -> None:
    prompt = CARDINAL.telegram.bot.send_message(call.message.chat.id, "📈 Отправьте процент прибыли, например: <code>10</code>")
    CARDINAL.telegram.bot.register_next_step_handler(prompt, _receive_profit)


def _receive_profit(message: Any) -> None:
    if not _authorized(message): return
    try: value = float((message.text or "").replace(",", "."))
    except ValueError:
        CARDINAL.telegram.bot.send_message(message.chat.id, "❌ Нужен процент числом.", reply_markup=_back_button()); return
    if not 0 <= value <= 500:
        CARDINAL.telegram.bot.send_message(message.chat.id, "❌ Допустимо от 0 до 500%.", reply_markup=_back_button()); return
    _api_cfg()["profit_percent"] = value
    _save_config()
    CARDINAL.telegram.bot.send_message(message.chat.id, f"✅ Прибыль установлена: {value:g}%", reply_markup=_back_button())


def _ask_section(call: Any) -> None:
    prompt = CARDINAL.telegram.bot.send_message(call.message.chat.id,
        "🎮 <b>ДОБАВЛЕНИЕ АВТОЛОТА</b>\n\nОтправьте только ID раздела FunPay.\n\n"
        "Пример: <code>959</code>\n\nНазвание игры плагин определит автоматически.")
    CARDINAL.telegram.bot.register_next_step_handler(prompt, _receive_section)


def _receive_section(message: Any) -> None:
    if not _authorized(message): return
    node = (message.text or "").strip()
    if not node.isdigit():
        CARDINAL.telegram.bot.send_message(message.chat.id, "❌ Отправьте только цифровой ID раздела, например: 959", reply_markup=_back_button()); return
    node_id = int(node)
    try:
        subcategory = next(
            (item for item in CARDINAL.account.subcategories if int(getattr(item, "id", 0)) == node_id),
            None,
        )
        if subcategory is None:
            raise RuntimeError("Раздел FunPay с таким ID не найден")
        category = getattr(subcategory, "category", None)
        query = str(getattr(category, "name", "") or getattr(subcategory, "name", "")).strip()
        query = re.sub(r"\s*\([^)]*\)\s*$", "", query).strip()
        if not query:
            raise RuntimeError("Не удалось определить название раздела FunPay")
        products = _api_products(query, 20)
    except Exception as exc:
        CARDINAL.telegram.bot.send_message(message.chat.id, "❌ " + html.escape(_short_error_text(exc)), reply_markup=_back_button()); return
    if not products:
        CARDINAL.telegram.bot.send_message(message.chat.id, "Ничего не найдено.", reply_markup=_back_button()); return
    TEMP_CATALOG[message.from_user.id] = {"node_id": node_id, "query": query, "products": products}
    kb = InlineKeyboardMarkup(row_width=1)
    for index, product in enumerate(products[:20]):
        name = str(product.get("name") or product.get("title") or "Без названия")
        kb.add(InlineKeyboardButton(name[:55], callback_data=f"steamgift:cat_product:{index}"))
    kb.add(InlineKeyboardButton("◀️ Главное меню", callback_data="steamgift:menu"))
    CARDINAL.telegram.bot.send_message(message.chat.id, "🎮 Выберите товар STEAMGIFTS:", reply_markup=kb)


def _catalog_choose_product(call: Any, index: int) -> None:
    temp = TEMP_CATALOG.get(call.from_user.id)
    if not temp or index >= len(temp["products"]):
        raise RuntimeError("Поиск устарел. Запустите добавление заново")
    product = temp["products"][index]
    temp["product_index"] = index
    regions = _available_regions(product)
    if not regions:
        raise RuntimeError("У товара нет регионов с доступной ценой")
    kb = InlineKeyboardMarkup(row_width=3)
    for region, price in regions:
        kb.add(InlineKeyboardButton(f"{region} — {price:g} ₽", callback_data=f"steamgift:cat_region:{region}"))
    kb.add(InlineKeyboardButton("◀️ Главное меню", callback_data="steamgift:menu"))
    name = html.escape(str(product.get("name") or product.get("title") or "Товар"))
    _edit_or_send(call, f"🎮 <b>{name}</b>\n\nВыберите регион:", kb)


def _catalog_create(call: Any, region: str) -> None:
    temp = TEMP_CATALOG.get(call.from_user.id)
    if not temp or "product_index" not in temp:
        raise RuntimeError("Выбор устарел. Запустите добавление заново")
    product = temp["products"][temp["product_index"]]
    prices = dict(_available_regions(product))
    if region not in prices:
        raise RuntimeError("Товар недоступен в выбранном регионе")
    bot = CARDINAL.telegram.bot
    bot.answer_callback_query(call.id, "Создаю лот…")
    bot.send_message(
        call.message.chat.id,
        f"⏳ Создаю и настраиваю лот FunPay… (плагин v{VERSION})\n\n"
        "Обычно это занимает несколько секунд. Если FunPay ограничивает частоту "
        "запросов (ошибка 429), ожидание может вырасти до минуты — я напишу, когда закончу.",
    )
    # Убираем выбор сразу: повторное нажатие кнопки не создаст второй такой же лот.
    TEMP_CATALOG.pop(call.from_user.id, None)
    threading.Thread(
        target=_catalog_create_worker,
        args=(call.message.chat.id, int(temp["node_id"]), product, region, prices[region]),
        name="SteamgiftLotCreate",
        daemon=True,
    ).start()


def _catalog_create_worker(tg_chat_id: int, node_id: int, product: dict[str, Any],
                           region: str, purchase_price: float) -> None:
    """Создаёт лот в фоне, чтобы не блокировать Telegram-бота на время запросов к FunPay."""
    bot = CARDINAL.telegram.bot
    done = threading.Event()

    def _watchdog() -> None:
        minutes = 0
        while not done.wait(60):
            minutes += 1
            try:
                bot.send_message(
                    tg_chat_id,
                    f"⏳ Всё ещё создаю лот — прошло {minutes} мин.\n\n"
                    "FunPay отвечает очень медленно: почти наверняка он ограничивает частоту "
                    "запросов (ошибка 429). Проверьте логи Cardinal — там должны быть жёлтые "
                    "предупреждения «429 (Too Many Requests)». Продолжаю ждать…",
                )
            except Exception:
                pass
            if minutes >= 5:
                try:
                    bot.send_message(
                        tg_chat_id,
                        "⚠️ Прошло больше 5 минут — FunPay жёстко лимитирует аккаунт.\n\n"
                        "Рекомендую перезапустить Cardinal и попробовать позже. Перед повторной "
                        "попыткой проверьте свои лоты на FunPay: лот мог уже создаться.",
                        reply_markup=_back_button(),
                    )
                except Exception:
                    pass
                return

    threading.Thread(target=_watchdog, name="SteamgiftLotCreateWatchdog", daemon=True).start()
    try:
        result = _create_funpay_lot(node_id, product, region, purchase_price)
    except Exception as exc:
        LOGGER.exception("Не удалось создать автолот")
        try:
            bot.send_message(tg_chat_id, "❌ Не удалось создать лот: " + html.escape(_short_error_text(exc)),
                             reply_markup=_back_button())
        except Exception:
            LOGGER.exception("Не удалось отправить сообщение об ошибке в Telegram")
        return
    finally:
        done.set()
    pricing = result["pricing"]
    lot_id = result["lot_id"]
    lot_url = f"https://funpay.com/lots/offer?id={lot_id}"
    text = ("✅ <b>ЛОТ СОЗДАН</b>\n\n"
            f"🆔 FunPay: <a href=\"{lot_url}\">{lot_id}</a>\n"
            f"🌍 Регион: <b>{region}</b>\n"
            f"💳 Закупка: <b>{pricing['purchase']:.2f} ₽</b>\n"
            f"🎁 Начисление: <b>{pricing['reward']:g}%</b>\n"
            f"📦 Цена лота: <b>{pricing['lot']:.0f} ₽</b>\n"
            f"👤 Покупатель увидит: <b>≈{pricing['buyer']:.0f} ₽</b>\n"
            f"💰 Прибыль: <b>{pricing['profit']:.2f} ₽</b>\n"
            f"⏱ Создание заняло: <b>{result.get('elapsed', 0):.0f} сек.</b>")
    if result.get("activation_warning"):
        text += "\n\n" + result["activation_warning"]
    text += "\n\n🔎 Откройте лот на FunPay и проверьте параметры (игра, издание, регион) перед продажей."
    try:
        bot.send_message(tg_chat_id, text, reply_markup=_back_button(), disable_web_page_preview=True)
    except TypeError:
        bot.send_message(tg_chat_id, text, reply_markup=_back_button())

def _clean_instruction(text: str) -> str:
    """Убирает повторный заголовок, если он уже добавлен через меню."""
    lines = text.strip().splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    if lines and set(lines[0].strip()) <= {"━", "─", "-"}:
        lines.pop(0)
    if lines and "СПАСИБО ЗА ПОКУПКУ" in lines[0].upper():
        lines.pop(0)
    if lines and set(lines[0].strip()) <= {"━", "─", "-"}:
        lines.pop(0)
    while lines and not lines[0].strip():
        lines.pop(0)
    return "\n".join(lines).strip()


def _new_order_message(order_id: str, lot_name: str, order_date: str) -> str:
    instruction = _clean_instruction(str(CONFIG.get("instruction") or DEFAULT_INSTRUCTION))
    return (
        "━━━━━━━━━━━━━━━━━━\n"
        "🎁 СПАСИБО ЗА ПОКУПКУ!\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"🧾 Заказ: #{order_id}\n"
        f"🛒 Товар: {lot_name}\n"
        f"📅 Дата: {order_date}\n\n"
        + instruction
    )


def _invalid_link_message() -> str:
    return (
        "❌ ССЫЛКА НЕ РАСПОЗНАНА\n\n"
        "Проверьте ссылку и отправьте её ещё раз в формате:\n"
        "https://steamcommunity.com/profiles/xxxxxxxxxxxxxxxxx\n\n"
        "⚠️ После /profiles/ должны находиться только цифры."
    )


def _confirm_message(url: str) -> str:
    return (
        "━━━━━━━━━━━━━━━━━━\n"
        "🔎 ПОДТВЕРЖДЕНИЕ ПРОФИЛЯ\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"🎮 Steam-профиль:\n{url}\n\n"
        "Проверьте ссылку внимательно:\n"
        "✅ Отправьте +, если всё верно.\n"
        "❌ Отправьте -, если хотите указать другую ссылку."
    )


def _accepted_message(order: dict[str, Any]) -> str:
    return (
        "━━━━━━━━━━━━━━━━━━\n"
        "✅ ДАННЫЕ ПРИНЯТЫ\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"🧾 Заказ: #{order['order_id']}\n"
        f"🎮 Профиль: {order['steam_url']}\n"
        f"📅 Передано: {_date_text()}\n\n"
        "📨 Данные отправлены продавцу. Ожидайте выполнения заказа — бот сообщит об изменении статуса."
    )


def _order_keyboard(order_id: str, status: str) -> InlineKeyboardMarkup:
    keyboard = InlineKeyboardMarkup(row_width=2)
    if status == "processing":
        keyboard.add(
            InlineKeyboardButton("⏳ В обработке", callback_data="steamgift:noop"),
            InlineKeyboardButton("✅ Завершить", callback_data="steamgift:done:" + order_id),
        )
    else:
        keyboard.add(
            InlineKeyboardButton("▶️ В обработку", callback_data="steamgift:work:" + order_id),
            InlineKeyboardButton("✅ Завершить", callback_data="steamgift:done:" + order_id),
        )
    keyboard.add(InlineKeyboardButton("🗑 Удалить заказ", callback_data="steamgift:delete:" + order_id))
    return keyboard


def _telegram_order_text(order: dict[str, Any]) -> str:
    lot_id = str(order.get("lot_id", ""))
    lot_url = "https://funpay.com/lots/offer?id=" + lot_id
    return (
        "━━━━━━━━━━━━━━━━━━\n"
        "🎁 <b>НОВЫЙ ЗАКАЗ STEAMGIFT</b>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"✅ <b>Оплата:</b> получена\n"
        f"✅ <b>Steam-профиль:</b> подтверждён\n"
        f"⬜ <b>Выполнение:</b> ожидает обработки\n\n"
        f"🧾 <b>Номер:</b> #{html.escape(str(order.get('order_id', '—')))}\n"
        f"🛒 <b>Название:</b> {html.escape(str(order.get('lot_name', 'Steam Gift')))}\n"
        f"👤 <b>Покупатель:</b> {html.escape(str(order.get('buyer_username', 'Неизвестно')))}\n"
        f"📅 <b>Дата:</b> {html.escape(str(order.get('date_text', '—')))}\n"
        f"🔗 <b>Лот:</b> {lot_url}\n"
        f"🎮 <b>Профиль:</b> {html.escape(str(order.get('steam_url', '—')))}\n\n"
        "Выберите действие:"
    )


def _notify_telegram(order: dict[str, Any]) -> None:
    if CARDINAL is None or CARDINAL.telegram is None:
        LOGGER.warning("Telegram не настроен; заказ #%s сохранён", order.get("order_id"))
        return
    CARDINAL.telegram.send_notification(
        _telegram_order_text(order),
        _order_keyboard(str(order["order_id"]), str(order.get("status", "confirmed"))),
    )


def on_new_order(cardinal: Cardinal, event: NewOrderEvent, *args: Any) -> None:
    if not CONFIG.get("enabled", True):
        return
    source = event.order
    order_id = str(source.id)

    lot_id = _get_lot_id(event)
    lot = CONFIG.get("lots", {}).get(str(lot_id)) if lot_id else None
    if lot is None:
        lot_id = _lot_id_from_full_order(order_id)
        lot = CONFIG.get("lots", {}).get(str(lot_id)) if lot_id else None
    if lot is None:
        lot_id, lot = _find_lot_by_name(str(getattr(source, "description", "") or ""))
    if not lot or not lot.get("enabled", True):
        return

    chat_id = getattr(source, "chat_id", None)
    if not chat_id and cardinal is not None:
        # В старых версиях FunPayAPI у заказа нет chat_id — ищем чат по имени покупателя.
        try:
            chat = cardinal.account.get_chat_by_name(str(source.buyer_username), True)
            chat_id = getattr(chat, "id", None)
        except Exception:
            LOGGER.debug("Не удалось найти чат покупателя %s", source.buyer_username, exc_info=True)

    with LOCK:
        if order_id in STATE.setdefault("orders", {}):
            return
        record = {
            "order_id": order_id,
            "lot_id": lot_id,
            "lot_name": str(lot.get("name") or source.description or "Steam Gift"),
            "buyer_username": str(source.buyer_username),
            "chat_id": chat_id,
            "chat_name": str(source.buyer_username),
            "steam_url": None,
            "status": "awaiting_link",
            "date_text": _date_text(getattr(source, "date", None)),
            "created_at": int(time.time()),
        }
        STATE["orders"][order_id] = record
        if chat_id is not None:
            STATE.setdefault("chats", {})[str(chat_id)] = order_id
        _save_state()

    if chat_id is None:
        # Чат привяжется автоматически, когда покупатель напишет первое сообщение.
        LOGGER.warning("Заказ #%s сохранён, но чат покупателя пока не найден", order_id)
        return

    _send_funpay(
        chat_id,
        _new_order_message(order_id, record["lot_name"], record["date_text"]),
        str(source.buyer_username),
    )


def on_new_message(cardinal: Cardinal, event: Any) -> None:
    """Обрабатывает входящее сообщение ровно один раз и игнорирует ответы бота."""
    old_mode = bool(getattr(cardinal, "old_mode_enabled", False))

    if hasattr(event, "message"):
        # В старом режиме это же сообщение приходит через LastChatMessageChangedEvent.
        if old_mode:
            return
        message = event.message
        if message.author_id == cardinal.account.id or getattr(message, "by_bot", False) or not message.text:
            return
        chat_id = message.chat_id
        chat_name = message.chat_name
        text = message.text.strip()
        event_key = f"new:{getattr(message, 'id', '')}:{chat_id}"
    elif hasattr(event, "chat"):
        # В новом режиме LastChatMessageChangedEvent дублирует NewMessageEvent.
        if not old_mode:
            return
        chat = event.chat
        if (
            not getattr(chat, "unread", False)
            or getattr(chat, "last_by_bot", False)
            or getattr(chat, "last_by_vertex", False)
        ):
            return
        chat_id = chat.id
        chat_name = chat.name
        text = str(getattr(chat, "last_message_text", "") or str(chat)).strip()
        if not text:
            return
        event_key = f"old:{chat_id}:{getattr(chat, 'node_msg_id', '')}:{text}"
    else:
        return

    # Cardinal может прислать одно и то же событие повторно в соседних циклах.
    now = time.time()
    with LOCK:
        for key, created_at in list(SEEN_EVENTS.items()):
            if now - created_at > 120:
                SEEN_EVENTS.pop(key, None)
        if event_key in SEEN_EVENTS:
            return
        SEEN_EVENTS[event_key] = now

    with LOCK:
        order_id = STATE.get("chats", {}).get(str(chat_id))
        order = STATE.get("orders", {}).get(str(order_id)) if order_id else None

        # В заказе FunPay chat_id иногда выглядит как users-12345, а во входящем
        # сообщении приходит уже числовой ID чата. В таком случае находим заказ
        # по имени покупателя и запоминаем настоящий ID чата.
        if not order and chat_name:
            candidates = [
                value for value in STATE.get("orders", {}).values()
                if str(value.get("buyer_username", "")).casefold() == str(chat_name).casefold()
                and value.get("status") in ("awaiting_link", "awaiting_confirmation")
            ]
            if candidates:
                order = max(candidates, key=lambda value: int(value.get("created_at", 0)))
                order_id = str(order["order_id"])
                order["chat_id"] = chat_id
                order["chat_name"] = chat_name
                STATE.setdefault("chats", {})[str(chat_id)] = order_id
                _save_state()

        if not order or order.get("status") not in ("awaiting_link", "awaiting_confirmation"):
            return

        if order["status"] == "awaiting_link":
            steam_url = _normalize_steam_url(text)
            if not steam_url:
                reply = _invalid_link_message()
                notify = None
            else:
                order["steam_url"] = steam_url
                order["status"] = "awaiting_confirmation"
                _save_state()
                reply = _confirm_message(steam_url)
                notify = None
        elif text == "-":
            order["steam_url"] = None
            order["status"] = "awaiting_link"
            _save_state()
            reply = "🔄 Хорошо! Отправьте новую ссылку на Steam-профиль."
            notify = None
        elif text == "+":
            order["status"] = "confirmed"
            order["confirmed_at"] = int(time.time())
            _save_state()
            reply = _accepted_message(order)
            notify = dict(order)
        else:
            reply = "ℹ️ Для подтверждения отправьте +, а для замены ссылки отправьте -."
            notify = None

    if notify:
        started, api_message = _start_api_order(notify)
        if started:
            reply = api_message
        elif api_message:
            reply = "❌ Не удалось создать заказ STEAMGIFTS. Продавец уведомлён."
            notify["api_error"] = api_message
    _send_funpay(chat_id, reply, chat_name)
    if notify:
        try:
            _notify_telegram(STATE.get("orders", {}).get(str(notify["order_id"]), notify))
            if notify.get("api_error") and CARDINAL and CARDINAL.telegram:
                CARDINAL.telegram.send_notification("❌ STEAMGIFTS API: " + html.escape(str(notify["api_error"])))
        except Exception:
            LOGGER.exception("Не удалось отправить заказ в Telegram")

def _authorized(obj: Any) -> bool:
    if CARDINAL is None or CARDINAL.telegram is None:
        return False
    user = getattr(obj, "from_user", None)
    return bool(user and user.id in getattr(CARDINAL.telegram, "authorized_users", {}))


def _main_menu() -> InlineKeyboardMarkup:
    enabled = CONFIG.get("enabled", True)
    keyboard = InlineKeyboardMarkup(row_width=2)
    keyboard.add(
        InlineKeyboardButton("📦 Мои лоты", callback_data="steamgift:menu_lots"),
        InlineKeyboardButton("📝 Инструкция", callback_data="steamgift:menu_instruction"),
    )
    keyboard.add(
        InlineKeyboardButton("📋 Активные заказы", callback_data="steamgift:menu_orders"),
        InlineKeyboardButton("📊 Статистика", callback_data="steamgift:menu_stats"),
    )
    keyboard.add(
        InlineKeyboardButton("🌐 STEAMGIFTS API", callback_data="steamgift:menu_api"),
        InlineKeyboardButton("🎮 Создать автолот", callback_data="steamgift:catalog_add"),
    )
    keyboard.add(
        InlineKeyboardButton(
            "🟢 Плагин включён" if enabled else "🔴 Плагин выключен",
            callback_data="steamgift:toggle",
        )
    )
    return keyboard


def _main_menu_text() -> str:
    lots_count = len(CONFIG.get("lots", {}))
    active = sum(1 for value in STATE.get("orders", {}).values() if value.get("status") != "completed")
    return (
        f"🎁 <b>STEAMGIFT — ПАНЕЛЬ УПРАВЛЕНИЯ</b> (v{VERSION})\n\n"
        f"📦 Настроено лотов: <b>{lots_count}</b>\n"
        f"📋 Активных заказов: <b>{active}</b>\n"
        f"⚙️ Состояние: <b>{'включён' if CONFIG.get('enabled', True) else 'выключен'}</b>\n\n"
        "Выберите нужный раздел:"
    )


def _edit_or_send(call: Any, text: str, keyboard: InlineKeyboardMarkup) -> None:
    bot = CARDINAL.telegram.bot
    try:
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id, reply_markup=keyboard)
    except Exception as exc:
        # Повторное нажатие той же кнопки — не дублируем сообщение.
        if "is not modified" in str(exc):
            return
        bot.send_message(call.message.chat.id, text, reply_markup=keyboard)


def _back_button() -> InlineKeyboardMarkup:
    keyboard = InlineKeyboardMarkup()
    keyboard.add(InlineKeyboardButton("◀️ Главное меню", callback_data="steamgift:menu"))
    return keyboard


def _lots_menu() -> tuple[str, InlineKeyboardMarkup]:
    lots = CONFIG.get("lots", {})
    lines = ["📦 <b>МОИ ЛОТЫ</b>", ""]
    keyboard = InlineKeyboardMarkup(row_width=1)
    if lots:
        for lot_id, lot in lots.items():
            mark = "✅" if lot.get("enabled", True) else "⛔"
            lines.append(f"{mark} <b>{html.escape(str(lot.get('name', 'Без названия')))}</b> — <code>{lot_id}</code>")
            keyboard.add(InlineKeyboardButton(
                f"⚙️ {lot.get('name', 'Без названия')} ({lot_id})",
                callback_data="steamgift:lot:" + lot_id,
            ))
    else:
        lines.append("Лоты ещё не добавлены.")
    keyboard.add(InlineKeyboardButton("➕ Добавить лот", callback_data="steamgift:add_lot"))
    keyboard.add(InlineKeyboardButton("◀️ Главное меню", callback_data="steamgift:menu"))
    return "\n".join(lines), keyboard


def _ask_add_lot(call: Any) -> None:
    bot = CARDINAL.telegram.bot
    prompt = bot.send_message(
        call.message.chat.id,
        "➕ <b>ДОБАВЛЕНИЕ ЛОТА</b>\n\n"
        "Отправьте ID и название через вертикальную черту.\n\n"
        "Пример:\n<code>73958261 | Steam Gift — подарок</code>",
    )
    bot.register_next_step_handler(prompt, _receive_new_lot)


def _receive_new_lot(message: Any) -> None:
    if not _authorized(message):
        return
    text = (message.text or "").strip()
    if "|" not in text:
        CARDINAL.telegram.bot.send_message(message.chat.id, "❌ Формат неверный. Откройте меню и попробуйте снова.", reply_markup=_back_button())
        return
    raw_id, raw_name = [part.strip() for part in text.split("|", 1)]
    if not raw_id.isdigit() or not raw_name:
        CARDINAL.telegram.bot.send_message(message.chat.id, "❌ Укажите цифровой ID и название лота.", reply_markup=_back_button())
        return
    CONFIG.setdefault("lots", {})[raw_id] = {"name": raw_name[:100], "enabled": True}
    _save_config()
    CARDINAL.telegram.bot.send_message(
        message.chat.id,
        f"✅ Лот <b>{html.escape(raw_name[:100])}</b> добавлен.\n🆔 ID: <code>{raw_id}</code>",
        reply_markup=_back_button(),
    )


def _ask_instruction(call: Any) -> None:
    prompt = CARDINAL.telegram.bot.send_message(
        call.message.chat.id,
        "✏️ Отправьте новый текст инструкции одним сообщением.\n\n"
        "Номер заказа, название и дата добавляются ботом автоматически.",
    )
    CARDINAL.telegram.bot.register_next_step_handler(prompt, _receive_instruction)


def _receive_instruction(message: Any) -> None:
    if not _authorized(message):
        return
    text = (message.text or "").strip()
    if not text:
        CARDINAL.telegram.bot.send_message(message.chat.id, "❌ Инструкция не может быть пустой.", reply_markup=_back_button())
        return
    CONFIG["instruction"] = text[:3000]
    _save_config()
    CARDINAL.telegram.bot.send_message(message.chat.id, "✅ Инструкция сохранена.", reply_markup=_back_button())


STATUS_NAMES = {
    "awaiting_link": "🔗 Ожидает ссылку",
    "awaiting_confirmation": "🔎 Ожидает подтверждение",
    "confirmed": "🕓 Ожидает обработки",
    "processing": "⏳ В обработке",
}


def _remove_order(order_id: str, reason: str = "deleted") -> dict[str, Any] | None:
    """Полностью удаляет заказ и все привязки чатов к нему."""
    with LOCK:
        order = STATE.setdefault("orders", {}).pop(str(order_id), None)
        if not order:
            return None
        chats = STATE.setdefault("chats", {})
        for key, value in list(chats.items()):
            if str(value) == str(order_id):
                chats.pop(key, None)
        stats = STATE.setdefault("stats", {})
        stats[reason] = int(stats.get(reason, 0)) + 1
        _save_state()
        return order


def _orders_menu() -> tuple[str, InlineKeyboardMarkup]:
    orders = sorted(
        STATE.get("orders", {}).values(),
        key=lambda value: int(value.get("created_at", 0)),
        reverse=True,
    )
    keyboard = InlineKeyboardMarkup(row_width=1)
    if not orders:
        keyboard.add(InlineKeyboardButton("◀️ Главное меню", callback_data="steamgift:menu"))
        return "📋 <b>АКТИВНЫЕ ЗАКАЗЫ</b>\n\n✅ Активных заказов нет.", keyboard

    lines = ["📋 <b>АКТИВНЫЕ ЗАКАЗЫ</b>", "", "Нажмите на заказ для управления:"]
    for order in orders[:25]:
        order_id = str(order.get("order_id"))
        status = STATUS_NAMES.get(order.get("status"), "Без статуса")
        keyboard.add(InlineKeyboardButton(
            f"{status.split()[0]} #{order_id} — {order.get('buyer_username', 'Покупатель')}",
            callback_data="steamgift:order:" + order_id,
        ))
    keyboard.add(InlineKeyboardButton("◀️ Главное меню", callback_data="steamgift:menu"))
    return "\n".join(lines), keyboard


def _order_detail(order_id: str) -> tuple[str, InlineKeyboardMarkup] | None:
    order = STATE.get("orders", {}).get(str(order_id))
    if not order:
        return None
    status = str(order.get("status", "confirmed"))
    text = (
        "🎁 <b>УПРАВЛЕНИЕ ЗАКАЗОМ</b>\n\n"
        f"🧾 <b>Номер:</b> #{html.escape(str(order_id))}\n"
        f"🛒 <b>Товар:</b> {html.escape(str(order.get('lot_name', 'Steam Gift')))}\n"
        f"👤 <b>Покупатель:</b> {html.escape(str(order.get('buyer_username', 'Неизвестно')))}\n"
        f"📅 <b>Дата:</b> {html.escape(str(order.get('date_text', '—')))}\n"
        f"🎮 <b>Профиль:</b> {html.escape(str(order.get('steam_url') or 'ещё не указан'))}\n"
        f"📌 <b>Статус:</b> {STATUS_NAMES.get(status, 'Без статуса')}"
    )
    keyboard = _order_keyboard(str(order_id), status)
    keyboard.add(InlineKeyboardButton("◀️ К заказам", callback_data="steamgift:menu_orders"))
    return text, keyboard


def _stats_text() -> str:
    values = list(STATE.get("orders", {}).values())
    stats = STATE.get("stats", {})
    processing = sum(1 for value in values if value.get("status") == "processing")
    return (
        "📊 <b>СТАТИСТИКА STEAMGIFT</b>\n\n"
        f"📋 Активных заказов: <b>{len(values)}</b>\n"
        f"⏳ В обработке: <b>{processing}</b>\n"
        f"✅ Завершено: <b>{int(stats.get('completed', 0))}</b>\n"
        f"↩️ Возвратов: <b>{int(stats.get('refunded', 0))}</b>\n"
        f"🗑 Удалено вручную: <b>{int(stats.get('deleted', 0))}</b>"
    )


def on_telegram_callback(call: Any) -> None:
    if not _authorized(call):
        return
    bot = CARDINAL.telegram.bot
    data = call.data or ""

    if data == "steamgift:menu_api":
        text, keyboard = _api_menu(); _edit_or_send(call, text, keyboard); bot.answer_callback_query(call.id); return
    if data == "steamgift:api_token":
        bot.answer_callback_query(call.id); _ask_api_token(call); return
    if data == "steamgift:api_check":
        try:
            value = _api_balance(); balance = value.get("balance", value)
            amount = balance.get("amount", "—") if isinstance(balance, dict) else "—"
            bot.answer_callback_query(call.id, "API работает", show_alert=False)
            bot.send_message(call.message.chat.id, f"✅ API подключён. Баланс: <b>{amount} ₽</b>", reply_markup=_back_button())
        except Exception as exc:
            bot.answer_callback_query(call.id, "Ошибка API", show_alert=True)
            bot.send_message(call.message.chat.id, "❌ " + html.escape(_short_error_text(exc)), reply_markup=_back_button())
        return
    if data == "steamgift:api_test_toggle":
        _api_cfg()["test_mode"] = not _api_cfg().get("test_mode", True); _save_config()
        text, keyboard = _api_menu(); _edit_or_send(call, text, keyboard); bot.answer_callback_query(call.id); return
    if data == "steamgift:api_profit":
        bot.answer_callback_query(call.id); _ask_profit(call); return
    if data == "steamgift:catalog_add":
        bot.answer_callback_query(call.id); _ask_section(call); return
    if data.startswith("steamgift:cat_product:"):
        try: _catalog_choose_product(call, int(data.rsplit(":", 1)[1])); bot.answer_callback_query(call.id)
        except Exception as exc: bot.answer_callback_query(call.id, str(exc)[:190], show_alert=True)
        return
    if data.startswith("steamgift:cat_region:"):
        try: _catalog_create(call, data.rsplit(":", 1)[1])
        except Exception as exc:
            LOGGER.exception("Не удалось создать автолот")
            bot.send_message(call.message.chat.id, "❌ Не удалось создать лот: " + html.escape(_short_error_text(exc)), reply_markup=_back_button())
        return

    if data == "steamgift:noop":
        bot.answer_callback_query(call.id, "Статус уже установлен.")
        return
    if data == "steamgift:menu":
        _edit_or_send(call, _main_menu_text(), _main_menu())
    elif data == "steamgift:menu_lots":
        text, keyboard = _lots_menu()
        _edit_or_send(call, text, keyboard)
    elif data == "steamgift:add_lot":
        bot.answer_callback_query(call.id)
        _ask_add_lot(call)
        return
    elif data.startswith("steamgift:lot:"):
        lot_id = data.rsplit(":", 1)[1]
        lot = CONFIG.get("lots", {}).get(lot_id)
        if not lot:
            bot.answer_callback_query(call.id, "Лот не найден.", show_alert=True)
            return
        keyboard = InlineKeyboardMarkup(row_width=2)
        keyboard.add(
            InlineKeyboardButton("⛔ Выключить" if lot.get("enabled", True) else "✅ Включить", callback_data="steamgift:lot_toggle:" + lot_id),
            InlineKeyboardButton("🗑 Удалить", callback_data="steamgift:lot_delete:" + lot_id),
        )
        keyboard.add(InlineKeyboardButton("◀️ К списку", callback_data="steamgift:menu_lots"))
        _edit_or_send(call, f"📦 <b>{html.escape(str(lot.get('name')))}</b>\n\n🆔 ID: <code>{lot_id}</code>", keyboard)
    elif data.startswith("steamgift:lot_toggle:"):
        lot_id = data.rsplit(":", 1)[1]
        lot = CONFIG.get("lots", {}).get(lot_id)
        if lot:
            lot["enabled"] = not lot.get("enabled", True)
            _save_config()
        text, keyboard = _lots_menu()
        _edit_or_send(call, text, keyboard)
    elif data.startswith("steamgift:lot_delete:"):
        lot_id = data.rsplit(":", 1)[1]
        CONFIG.get("lots", {}).pop(lot_id, None)
        _save_config()
        text, keyboard = _lots_menu()
        _edit_or_send(call, text, keyboard)
    elif data == "steamgift:menu_instruction":
        keyboard = InlineKeyboardMarkup()
        keyboard.add(InlineKeyboardButton("✏️ Изменить инструкцию", callback_data="steamgift:set_instruction"))
        keyboard.add(InlineKeyboardButton("◀️ Главное меню", callback_data="steamgift:menu"))
        current = html.escape(str(CONFIG.get("instruction") or DEFAULT_INSTRUCTION))
        _edit_or_send(call, "📝 <b>ТЕКУЩАЯ ИНСТРУКЦИЯ</b>\n\n" + current, keyboard)
    elif data == "steamgift:set_instruction":
        bot.answer_callback_query(call.id)
        _ask_instruction(call)
        return
    elif data == "steamgift:menu_orders":
        text, keyboard = _orders_menu()
        _edit_or_send(call, text, keyboard)
    elif data.startswith("steamgift:order:"):
        order_id = data.split(":", 2)[2]
        detail = _order_detail(order_id)
        if not detail:
            bot.answer_callback_query(call.id, "Заказ уже удалён.", show_alert=True)
            text, keyboard = _orders_menu()
            _edit_or_send(call, text, keyboard)
            return
        _edit_or_send(call, detail[0], detail[1])
    elif data.startswith("steamgift:delete:"):
        order_id = data.split(":", 2)[2]
        removed = _remove_order(order_id, "deleted")
        text, keyboard = _orders_menu()
        _edit_or_send(call, text, keyboard)
        bot.answer_callback_query(call.id, "Заказ удалён." if removed else "Заказ уже удалён.")
        return
    elif data == "steamgift:menu_stats":
        _edit_or_send(call, _stats_text(), _back_button())
    elif data == "steamgift:toggle":
        CONFIG["enabled"] = not CONFIG.get("enabled", True)
        _save_config()
        _edit_or_send(call, _main_menu_text(), _main_menu())
    elif data.startswith("steamgift:work:") or data.startswith("steamgift:done:"):
        _process_order_button(call)
        return
    else:
        bot.answer_callback_query(call.id, "Неизвестное действие.", show_alert=True)
        return
    bot.answer_callback_query(call.id)


def _process_order_button(call: Any) -> None:
    bot = CARDINAL.telegram.bot
    _, action, order_id = call.data.split(":", 2)
    with LOCK:
        order = STATE.get("orders", {}).get(order_id)
        if not order:
            bot.answer_callback_query(call.id, "Заказ уже удалён или закрыт.", show_alert=True)
            return
        saved = dict(order)

        if action == "work":
            if order.get("status") == "processing":
                bot.answer_callback_query(call.id, "Заказ уже находится в обработке.")
                return
            order["status"] = "processing"
            order["processing_at"] = int(time.time())
            saved = dict(order)
            _save_state()
            customer_text = (
                "━━━━━━━━━━━━━━━━━━\n"
                "⏳ ЗАКАЗ В ОБРАБОТКЕ\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                f"🧾 Заказ: #{order_id}\n"
                f"📅 Начало обработки: {_date_text()}\n\n"
                "👥 В течение 3 минут вам должна поступить заявка в друзья в Steam.\n\n"
                "✅ Пожалуйста, примите её, чтобы мы смогли отправить подарок.\n\n"
                "⚠️ До завершения заказа не меняйте ссылку на профиль и настройки аккаунта."
            )
        else:
            customer_text = (
                "━━━━━━━━━━━━━━━━━━\n"
                "✅ ЗАКАЗ УСПЕШНО ВЫПОЛНЕН\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                f"🧾 Заказ: #{order_id}\n"
                f"📅 Завершён: {_date_text()}\n\n"
                "🎁 Подарок отправлен, заказ успешно выполнен!\n\n"
                "📦 Перейдите в раздел «Покупки» на FunPay, проверьте получение подарка и подтвердите выполнение заказа.\n\n"
                "⭐ Если всё прошло хорошо, при желании оставьте отзыв — нам будет очень приятно.\n\n"
                "Спасибо за покупку! 💙"
            )

    _send_funpay(saved["chat_id"], customer_text, saved.get("chat_name"))

    if action == "work":
        detail = _order_detail(order_id)
        try:
            if detail:
                bot.edit_message_text(
                    detail[0], call.message.chat.id, call.message.message_id,
                    reply_markup=detail[1],
                )
        except Exception:
            try:
                bot.edit_message_reply_markup(
                    call.message.chat.id, call.message.message_id,
                    reply_markup=_order_keyboard(order_id, "processing"),
                )
            except Exception:
                LOGGER.debug("Не удалось обновить кнопки заказа", exc_info=True)
        bot.answer_callback_query(call.id, "Заказ переведён в обработку.")
        return

    _remove_order(order_id, "completed")
    keyboard = InlineKeyboardMarkup()
    keyboard.add(InlineKeyboardButton("📋 К активным заказам", callback_data="steamgift:menu_orders"))
    try:
        bot.edit_message_text(
            f"✅ <b>Заказ #{html.escape(order_id)} завершён</b>\n\nЗаказ удалён из списка активных.",
            call.message.chat.id,
            call.message.message_id,
            reply_markup=keyboard,
        )
    except Exception:
        LOGGER.debug("Не удалось обновить завершённый заказ", exc_info=True)
    bot.answer_callback_query(call.id, "Заказ завершён и удалён из активных.")


def on_order_status_changed(cardinal: Cardinal, event: Any, *args: Any) -> None:
    """Прекращает работу с заказом после закрытия или возврата на FunPay."""
    order_obj = getattr(event, "order", None)
    if order_obj is None:
        return
    order_id = str(getattr(order_obj, "id", ""))
    status = getattr(order_obj, "status", None)
    status_name = str(getattr(status, "name", status)).upper()
    if status_name in ("REFUNDED", "PARTIALLY_REFUNDED", "UNPAID"):
        _remove_order(order_id, "refunded")
    elif status_name == "CLOSED":
        _remove_order(order_id, "completed")

def telegram_menu(message: Any) -> None:
    if not _authorized(message):
        return
    CARDINAL.telegram.bot.send_message(message.chat.id, _main_menu_text(), reply_markup=_main_menu())


def init_plugin(cardinal: Cardinal, *args: Any) -> None:
    global CARDINAL
    CARDINAL = cardinal
    LOGGER.info("Steamgift %s инициализирован", VERSION)


def register_telegram(cardinal: Cardinal, *args: Any) -> None:
    global CARDINAL, TG_HANDLERS_REGISTERED
    CARDINAL = cardinal
    if TG_HANDLERS_REGISTERED or cardinal.telegram is None:
        return
    # В Cardinal есть общий callback-хэндлер, который показывает callback_data
    # как всплывающее окно. Поэтому хэндлер Steamgift ставим первым в очереди.
    bot = cardinal.telegram.bot
    handlers_before = len(bot.callback_query_handlers)
    cardinal.telegram.cbq_handler(
        on_telegram_callback,
        lambda call: (call.data or "").startswith("steamgift:"),
    )
    if len(bot.callback_query_handlers) > handlers_before:
        steamgift_handler = bot.callback_query_handlers.pop()
        bot.callback_query_handlers.insert(0, steamgift_handler)

    cardinal.telegram.msg_handler(telegram_menu, commands=["steamgift"])
    cardinal.add_telegram_commands(UUID, [("steamgift", "Панель Steamgift", True)])
    TG_HANDLERS_REGISTERED = True


BIND_TO_PRE_INIT = [init_plugin]
BIND_TO_POST_INIT = [register_telegram]
BIND_TO_POST_START = [register_telegram, start_api_monitor]
BIND_TO_NEW_ORDER = [on_new_order]
BIND_TO_NEW_MESSAGE = [on_new_message]
BIND_TO_LAST_CHAT_MESSAGE_CHANGED = [on_new_message]
BIND_TO_ORDER_STATUS_CHANGED = [on_order_status_changed]
