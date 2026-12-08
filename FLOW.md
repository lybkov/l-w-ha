# Полное описание флоу оформления заказа (`https://l-w.ru`)

Документ описывает пошаговый HTTP-флоу автоматического оформления заказа в сервисе «Люкс Вода» без использования браузера.

## Схема процесса

```mermaid
flowchart TD
    A["1. Авторизация: POST /api/v1/auth/"] --> B["2. Проверка аккаунта и адресов: GET /api/v1/init-data/"]
    B --> C["3. Выбор города: cookie selectedCityId + POST /api/v1/setCity/"]
    C --> D["4. Проверка корзины: GET /api/v1/cart/"]
    D -->|Не пуста| E["4a. Очистка: POST /api/v1/cart/clear/ + проверка GET /api/v1/cart/"]
    D -->|Пуста| F["5. Каталог и цены: GET /catalog/voda/ + POST /api/v1/products/get-balance/"]
    E --> F
    F --> G["6. Добавление 2 бутылок: POST /api/v1/products/add-to-cart/"]
    G --> H["7. Проверка корзины и установка cookie returnTareData"]
    H --> I["8. Загрузка формы заказа: GET /personal/order/make/"]
    I --> J["9. Расчёт завтрашней даты (Asia/Yekaterinburg) и проверка интервалов: GET /api/v1/user/delivery-time/"]
    J -->|Нет интервалов| K["Остановка выполнения"]
    J -->|Есть интервалы| L{"Режим --submit?"}
    L -->|Нет| M["Вывод сводки заказа и завершение (dry-run)"]
    L -->|Да, после подтверждения| N["10. Создание заказа (1 попытка): POST /personal/order/make/"]
    N --> O["11. Проверка номера и статуса: GET /personal/order/"]
```

## Пошаговое описание

### Шаг 1. Авторизация
- **Запрос:** `POST /api/v1/auth/` с JSON `{"login": "<EMAIL>", "password": "<PASSWORD>", "remember": "N"}`.
- **Результат:** `{"success": true}` и установка сессионных cookies (`PHPSESSID` и др.).
- **Примечание:** В браузере передаётся поле `yatoken` (Yandex SmartCaptcha), но сервер принимает запрос и без него. Если сервер вернёт ошибку или потребует CAPTCHA/SMS, выполнение останавливается.

### Шаг 2. Проверка авторизации и получение адресов
- **Запрос:** `GET /api/v1/init-data/`.
- **Проверки:**
  - `data.userData.isAuthorized === true`.
  - Чтение `data.userData.addresses` и `data.userData.defaultAddressId`.
  - Если сохранён 1 адрес — используется он; если несколько — используется `defaultAddressId` или запрашивается выбор у пользователя. Новый адрес не создаётся.
  - Из `data.tareItems` сохраняются цены возвратной тары по объёму (`volume`).

### Шаг 3. Установка города доставки
- **Действие:** Определяется `cityId` из `address.UF_GORODID` (для Екатеринбурга — `81`).
- Устанавливается cookie `selectedCityId=<cityId>` для домена `l-w.ru` и отправляется `POST /api/v1/setCity/` (`cityId=<cityId>`).
- Это необходимо, чтобы цены, наличие и корзина соответствовали городу адреса доставки.

### Шаг 4. Получение и очистка корзины
- **Запрос:** `GET /api/v1/cart/`.
- **Логика:**
  - Если `items` и `itemsDelay` пусты — очистка пропускается.
  - Если есть товары — вызывается `POST /api/v1/cart/clear/`, затем повторный `GET /api/v1/cart/` подтверждает, что корзина пуста.

### Шаг 5. Получение каталога воды и цен
- **Запросы:** `GET /catalog/voda/` (извлекаются `id`, название, URL, кратность `countInPackage`), затем `POST /api/v1/products/get-balance/` с `productId[i]=<ID>`.
- По выбранному `product_id` (по умолчанию `77684` — «Вода 19л дп») проверяется наличие товара в каталоге.

### Шаг 6. Добавление товара в корзину
- **Запрос:** `POST /api/v1/products/add-to-cart/` с form-data `products[0][id]=<ID>&products[0][quantity]=2`.
- **Проверка:** Повторный `GET /api/v1/cart/` должен вернуть 1 позицию с `quantity === 2` и итоговой стоимостью `sum`.

### Шаг 7. Подготовка cookie `returnTareData`
- Серверная логика `/personal/order/make/` делает `302` редирект на `/personal/cart/`, если отсутствует cookie `returnTareData`.
- Из данных корзины и `data.tareItems` формируется JSON-массив:
  `[{"cartItemId": ..., "productId": ..., "volume": ..., "quantity": ..., "price": ...}]`
  и записывается в cookie `returnTareData` (URL-encoded).

### Шаг 8. Загрузка страницы оформления заказа
- **Запрос:** `GET /personal/order/make/` (`follow_redirects=False`, ожидается HTTP `200`).
- Из HTML извлекаются:
  - `bitrix_sessid` (`sessid`);
  - `:initial-data` тега `<order-form>`: `paySystems`, `delivery`, `props` (`ORDER_PROP_1` ФИО, `ORDER_PROP_2` Email, `ORDER_PROP_3` Телефон, `ORDER_PROP_4` Индекс и др.).

### Шаг 9. Расчёт даты доставки и выбор интервала
- Текущая дата определяется в часовом поясе `Asia/Yekaterinburg`, к ней прибавляется 1 календарный день (`DD.MM.YYYY`).
- **Запрос:** `GET /api/v1/user/delivery-time/?deliveryDate=<DD.MM.YYYY>&addressId=<UF_XML_ID>&selectedCityId=<cityId>`.
- Если `items` пуст — доставка на завтра недоступна, выполнение останавливается.
- Выбирается первый доступный бесплатный интервал (`pay === false`, при отсутствии — первый из списка). Поле `ORDER_PROP_35` устанавливается в `"day"` (или `"operational"` при `pay === true`).

### Шаг 10. Проверка параметров и создание заказа (`--submit`)
- Перед отправкой проверяются обязательные поля (`ORDER_PROP_1`, `ORDER_PROP_3`, `ORDER_PROP_4`, `ORDER_PROP_7`, `ORDER_PROP_21`, `ORDER_PROP_22`), выбирается офлайн-оплата (`12` «Картой курьеру» или `1` «Наличные курьеру», онлайн-оплата `16` исключена), комментарий строго `тестовый заказ`.
- В режиме без `--submit` выводится сводка заказа и скрипт завершается.
- В режиме `--submit` после подтверждения пользователя:
  - Фиксируются все известные `existing_order_ids` из `GET /personal/order/` и время `created_ts`; состояние `pending_operation` сохраняется на диск до отправки `POST` (при ошибке сохранения запрос не отправляется).
  - Отправляется ровно один запрос `POST /personal/order/make/` с `confirmorder=Y` (без повторных попыток при тайм-ауте, сетевой ошибке или HTTP 5xx).
  - Номер из `{"redirect": "...ORDER_ID=..."}` используется только как кандидат; подтверждение успеха выполняется исключительно после строгого сопоставления с `GET /personal/order/` (состав, количество, адрес, дата, итоговая стоимость, время создания, способ оплаты). При отсутствии подтверждения сохраняется состояние `uncertain` и отправляются уведомления My и Home Assistant (`persistent_notification`).

### Шаг 11. Проверка созданного заказа
- **Запрос:** `GET /personal/order/`.
- Из атрибута `:orders-data` тега `<orders-history>` извлекаются номер (`id`) и статус (`status`) созданного заказа.
