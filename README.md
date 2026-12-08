# Lux Water для Home Assistant

Интеграция Home Assistant (HACS) для автоматического заказа воды в сервисе «Люкс Вода» (`https://l-w.ru`) с оплатой **картой курьеру**, поддержкой голосового управления через стандартные сценарии и уведомлениями в сервис **My**.

## Установка через HACS

1. Откройте **HACS → Интеграции → ⋮ → Пользовательские репозитории**.
2. Добавьте URL репозитория, категория: **Интеграция**.
3. Установите **Lux Water** и перезапустите Home Assistant.
4. Перейдите в **Настройки → Устройства и службы → Добавить интеграцию → Lux Water**.
5. Введите **электронную почту** и **пароль** от `l-w.ru`, выберите адрес доставки, комментарий и при необходимости настройте уведомления **My**.

## Сущности

- `button.lux_water_order` — оформить заказ (2 бутылки «Вода 19л дп», доставка на завтра по `Asia/Yekaterinburg`, первый бесплатный интервал, оплата картой курьеру)
- `button.lux_water_test_notification` — отправить тестовое уведомление в My
- `sensor.lux_water_status` — состояние интеграции (`ready`, `ordering`, `uncertain`, `error`)
- `sensor.lux_water_last_order` — номер последнего заказа
- `sensor.lux_water_last_order_date` — время оформления
- `sensor.lux_water_delivery_date` — дата доставки
- `sensor.lux_water_order_price` — стоимость (`₽`)
- `sensor.lux_water_notification_status` — состояние уведомлений My
- `sensor.lux_water_notification_queue` — размер очереди уведомлений

## Голосовое управление

Создайте сценарий через GUI (**Настройки → Автоматизации и сцены → Сценарии**) с действием `button.press` для `button.lux_water_order` (режим `single`) и подключите его к голосовому ассистенту:

```yaml
alias: Заказать воду
sequence:
  - action: button.press
    target:
      entity_id: button.lux_water_order
mode: single
```

## Документация

- [API.md](API.md) — HTTP API сервиса «Люкс Вода»
- [FLOW.md](FLOW.md) — пошаговый флоу оформления заказа
- [REQUIREMENTS.md](REQUIREMENTS.md) — требования проекта
- [ROADMAP.md](ROADMAP.md) — дорожная карта
- [AGENTS.md](AGENTS.md) — правила разработки
