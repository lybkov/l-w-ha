# LUX WATER API (`https://l-w.ru`)

Документация основана на фактически обнаруженных HTTP-запросах фронтенда (Bitrix + Vue.js).

## 1. Авторизация

- **Endpoint:** `POST /api/v1/auth/`
- **Content-Type:** `application/json`
- **Запрос (`login` — электронная почта аккаунта):**
  ```json
  {
    "login": "<EMAIL>",
    "password": "<PASSWORD>",
    "remember": "N"
  }
  ```
- **Ответ:**
  ```json
  {
    "success": true
  }
  ```
- **Примечание:** В браузере передаётся также `yatoken` (Yandex SmartCaptcha), однако при прямом запросе сервер принимает авторизацию без `yatoken` и устанавливает cookie сессии (`PHPSESSID` и др.).

## 2. Проверка авторизации, данные аккаунта и сохранённые адреса

- **Endpoint:** `GET /api/v1/init-data/`
- **Ответ (фрагмент):**
  ```json
  {
    "data": {
      "selectedCityId": 70,
      "cities": [{"ID": "81", "NAME": "Екатеринбург", "UF_MIN_SUMM": 500}],
      "tareItems": [{"volume": "19000", "price": 400}],
      "userData": {
        "id": "12345",
        "isAuthorized": true,
        "name": "<FIO>",
        "phone": "<PHONE>",
        "email": "<EMAIL>",
        "defaultAddressId": null,
        "addresses": [
          {
            "ID": "<ADDRESS_ID>",
            "UF_NAME": "<FULL_ADDRESS>",
            "UF_XML_ID": "<ADDRESS_XML_ID>",
            "UF_GORODID": "81"
          }
        ]
      }
    }
  }
  ```

## 3. Выбор города

- **Endpoint:** `POST /api/v1/setCity/`
- **Content-Type:** `application/x-www-form-urlencoded`
- **Параметры:** `cityId=81` (плюс cookie `selectedCityId=81`)
- **Ответ:** `{"success": true}`

## 4. Получение корзины

- **Endpoint:** `GET /api/v1/cart/`
- **Ответ:**
  ```json
  {
    "items": [
      {
        "cartId": 123456,
        "productId": "77684",
        "quantity": 2,
        "price": 424,
        "sum": 848,
        "name": "Вода 19л дп",
        "volume": 19000
      }
    ],
    "itemsDelay": [],
    "sum": 848
  }
  ```

## 5. Очистка корзины

- **Endpoint:** `POST /api/v1/cart/clear/`
- **Ответ:** `{"success": true, ...}` (после чего `GET /api/v1/cart/` возвращает `"items": []`).

## 6. Каталог товаров и цены

- **Страница каталога:** `GET /catalog/voda/` (HTML с `<product v-if=... :initial="{ id: ..., countInPackage: '...' }">`)
- **Получение актуальных цен и остатков:** `POST /api/v1/products/get-balance/`
- **Параметры (form-data):** `productId[0]=77684&productId[1]=22916...`
- **Ответ:**
  ```json
  {
    "items": [
      {
        "productId": "77684",
        "price": 540
      }
    ]
  }
  ```

## 7. Добавление товара в корзину

- **Endpoint:** `POST /api/v1/products/add-to-cart/`
- **Content-Type:** `application/x-www-form-urlencoded`
- **Параметры:** `products[0][id]=77684&products[0][quantity]=2`
- **Ответ:**
  ```json
  {
    "success": true,
    "mainbox": [null],
    "messages": []
  }
  ```

## 8. Страница оформления заказа (получение `sessid`, свойств и способов оплаты)

- **Endpoint:** `GET /personal/order/make/`
- **Требуемые cookies:** `selectedCityId`, `returnTareData` (JSON-массив `[{"cartItemId": ..., "productId": ..., "volume": ..., "quantity": ..., "price": ...}]`, иначе сервер отвечает `302` на `/personal/cart/`).
- **Извлекаемые данные из HTML:**
  - `bitrix_sessid` (`sessid`)
  - атрибут `:initial-data` тега `<order-form>`: `paySystems`, `delivery`, `props` (`ORDER_PROP_1` ФИО, `ORDER_PROP_2` Email, `ORDER_PROP_3` Телефон, `ORDER_PROP_4` Индекс и др.)
  - атрибут `:addresses` тега `<order-form>`

## 9. Получение доступных дат и интервалов доставки

- **Endpoint:** `GET /api/v1/user/delivery-time/`
- **Query-параметры:**
  - `deliveryDate` — дата в формате `DD.MM.YYYY` (например, `09.12.2026`)
  - `addressId` — `UF_XML_ID` выбранного адреса
  - `selectedCityId` — ID города (например, `81`)
- **Ответ:**
  ```json
  {
    "items": [
      {"value": "09:00 - 14:00", "pay": true},
      {"value": "14:00 - 18:00", "pay": true},
      {"value": "18:00 - 21:00", "pay": true},
      {"value": "09:00 - 18:00", "pay": false},
      {"value": "09:00 - 14:00", "pay": false},
      {"value": "14:00 - 18:00", "pay": false},
      {"value": "18:00 - 21:00", "pay": false}
    ]
  }
  ```
- Поле `pay: false` соответствует бесплатному интервалу (`ORDER_PROP_35=day`), `pay: true` — платному/оперативному (`ORDER_PROP_35=operational`).

## 10. Создание заказа

- **Endpoint:** `POST /personal/order/make/`
- **Content-Type:** `application/x-www-form-urlencoded`
- **Поля формы:**
  - `confirmorder=Y`
  - `profile_change=N`
  - `is_ajax_post=Y`
  - `json=Y`
  - `sessid=<BITRIX_SESSID>`
  - `DELIVERY_ID=2`
  - `PAY_SYSTEM_ID=12` (или `1` — Наличные курьеру; не использовать `16` для исключения автоперехода на онлайн-оплату)
  - `ORDER_DESCRIPTION=тестовый заказ`
  - `ORDER_PROP_1=<FIO>`
  - `ORDER_PROP_2=<EMAIL>`
  - `ORDER_PROP_3=<PHONE>`
  - `ORDER_PROP_4=<ZIP>`
  - `ORDER_PROP_7=<ADDRESS>`
  - `ORDER_PROP_38=<ADDRESS_XML_ID>`
  - `ORDER_PROP_21=<DD.MM.YYYY>`
  - `ORDER_PROP_22=<INTERVAL>`
  - `ORDER_PROP_35=day` (или `operational`)
- **Ответ:** JSON вида `{"redirect": "/personal/order/make/?ORDER_ID=<ID>"}` или `{"error": "..."}`.

## 11. Проверка заказа (номер и статус)

- **Endpoint:** `GET /personal/order/`
- **Извлекаемые данные:** атрибут `:orders-data` тега `<orders-history>` содержит JSON-массив заказов с полями `id`, `timestamp`, `status`, `canceled`, `deliveryDate`, `deliveryTime`, `addressDelivery`, `paySystemName`, `sum`, `total`, `data` (`taraTotalPrice`, `orderDeliverySum`, `bonusesUsed`, `totalSum`, `userDateTime`), `items`. При редиректе `302` или отсутствии `<orders-history>` фиксируется ошибка авторизации/разбора HTML (а не пустая история).
