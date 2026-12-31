# Инструкция: добавление ролей Final License для тестирования на Demo (Unified Portal + Istiqdam)

Эта инструкция описывает, как выдать одному тестовому аккаунту (например, `1003946272`) все 4 роли для полного прохождения цепочки **Final License** на окружении **Demo**:

1. `mhrsd-license-admin` (Employee — `UP_MHRSD_LICENSE_ADMIN`)
2. `mhrsd-license-inspector-admin` (Inspector — `UP_MHRSD_LICENSE_INSPECTOR_ADMIN`)
3. `mhrsd-license-manager-admin` (Manager — `UP_MHRSD_LICENSE_MANAGER_ADMIN`)
4. `mhrsd-license-executive-admin` (Executive — `UP_MHRSD_LICENSE_EXECUTIVE_ADMIN`)

> **Важно про Bytebase:**
> В Bytebase перед запуском Change Data issue обязательно проверяйте целевое окружение в блоке **Stages** — должна быть выбрана база именно на **`demo`** (`demo > demo-shared-managed > ...`), а не `stage`.
> Если при `INSERT`/`UPDATE` возникает ошибка `permission denied`, проверьте владельца таблицы (`tableowner`) и оберните запросы в `SET ROLE <tableowner>; ... RESET ROLE;`.

---

## Зачем нужны две базы данных

* **`up_permission`** (`states`, `user_states`) — отвечает за **авторизацию и JWT-токен (`up_authorization`)**. По этим данным Istiqdam определяет, какие права (`UP_MHRSD_LICENSE_*`) есть у пользователя.
* **`up_establishment`** (`workspaces`) — отвечает за **отображение воркспейсов в UI** (`/up-establishment/v2/workspaces`) и переключение между ними.

Без записи в `up_establishment.workspaces` воркспейсы не появятся в списке в интерфейсе, а без `up_permission` переключение не даст прав и API Istiqdam вернёт `403`.

---

## Шаг 1. Проверка текущих ролей и прав в `up_permission`

Подключитесь в Bytebase к базе **`demo > demo-shared-managed > up_permission`** и проверьте, какие роли уже есть у пользователя (на примере `1003946272`):

```sql
-- 1. Какие license-роли уже есть в системе
SELECT id, name, url, status, scope
FROM public.states
WHERE name LIKE '%license%'
ORDER BY id;

-- 2. Какие license-роли уже выданы пользователю
SELECT us.id, us.state_id, s.name, us.worker_personal_number, us.new_workspace_id
FROM public.user_states us
JOIN public.states s ON s.id = us.state_id
WHERE us.worker_personal_number = '1003946272'
  AND s.name LIKE '%license%';

-- 3. (Опционально) Узнать владельца таблиц, если нужна смена роли через SET ROLE
SELECT current_user, tablename, tableowner
FROM pg_tables
WHERE schemaname = 'public'
  AND tablename IN ('states', 'user_states');
```

---

## Шаг 2. Создание недостающего `state` в `up_permission.states`

Если роли `mhrsd-license-manager-admin` (или другой нужной) ещё нет в `public.states`, синхронизируем sequence и добавляем её:

```sql
-- Синхронизируем sequence на случай ручных вставок id в прошлом
SELECT setval(
    pg_get_serial_sequence('public.states', 'id'),
    COALESCE((SELECT MAX(id) FROM public.states), 1)
);

-- Создаём mhrsd-license-manager-admin, если его ещё нет
INSERT INTO public.states (name, url, status, created_at, updated_at, scope)
SELECT
    'mhrsd-license-manager-admin',
    'https://spa-v2.istiqdam.demo.devops.takamol.support/admin/final-license-approval',
    'active'::public.statuses,
    NOW(),
    NOW(),
    'ajeer'::public.scopes
WHERE NOT EXISTS (
    SELECT 1 FROM public.states WHERE name = 'mhrsd-license-manager-admin'
)
RETURNING id, name;
```

---

## Шаг 3. Выдача ролей пользователю в `up_permission.user_states`

Добавляем пользователю `1003946272` недостающие роли (запрос идемпотентный благодаря `WHERE NOT EXISTS`, можно добавить в список нужные `name`):

```sql
INSERT INTO public.user_states (state_id, worker_personal_number, creator_personal_number, names, created_at)
SELECT
    s.id,
    '1003946272',
    '1003946272',
    '1003946272',
    NOW()
FROM public.states s
WHERE s.name IN (
    'mhrsd-license-admin',
    'mhrsd-license-inspector-admin',
    'mhrsd-license-manager-admin',
    'mhrsd-license-executive-admin'
)
  AND NOT EXISTS (
      SELECT 1
      FROM public.user_states us
      WHERE us.state_id = s.id
        AND us.worker_personal_number = '1003946272'
  );
```

---

## Шаг 4. Создание воркспейсов в `up_establishment.workspaces`

Переключитесь в Bytebase на базу **`demo > demo-shared-managed > up_establishment`** и создайте недостающие воркспейсы для `1003946272`:

```sql
-- Синхронизируем sequence для workspaces.id
SELECT setval(
    pg_get_serial_sequence('public.workspaces', 'id'),
    COALESCE((SELECT MAX(id) FROM public.workspaces), 1)
);

-- Создаём воркспейсы (если ещё не созданы) и возвращаем их id
INSERT INTO public.workspaces (
    personal_number, name, "default", point, type, url, vogue_counter, created_at, updated_at
)
SELECT
    '1003946272',
    v.name,
    false,
    0,
    'admin'::public.workspace_type,
    v.url,
    0,
    NOW(),
    NOW()
FROM (
    VALUES
        ('mhrsd-license-admin',           'https://spa-v2.istiqdam.demo.devops.takamol.support/admin/initial-license-approval'),
        ('mhrsd-license-inspector-admin', 'https://spa-v2.istiqdam.demo.devops.takamol.support/admin/final-license-approval'),
        ('mhrsd-license-manager-admin',   'https://spa-v2.istiqdam.demo.devops.takamol.support/admin/final-license-approval'),
        ('mhrsd-license-executive-admin', 'https://spa-v2.istiqdam.demo.devops.takamol.support/admin/final-license-approval')
) AS v(name, url)
WHERE NOT EXISTS (
    SELECT 1
    FROM public.workspaces w
    WHERE w.personal_number = '1003946272'
      AND w.name = v.name
      AND w.deleted_at IS NULL
)
RETURNING id, name;
```

Если `RETURNING` не сохранился, получить `id` можно так:

```sql
SELECT id, name, url
FROM public.workspaces
WHERE personal_number = '1003946272'
  AND name IN (
      'mhrsd-license-admin',
      'mhrsd-license-inspector-admin',
      'mhrsd-license-manager-admin',
      'mhrsd-license-executive-admin'
  )
  AND deleted_at IS NULL;
```

---

## Шаг 5. Привязка `new_workspace_id` в `up_permission.user_states`

Вернитесь в базу **`demo > demo-shared-managed > up_permission`** и пропишите `id` созданных воркспейсов в `user_states.new_workspace_id` (подставьте ваши `id` из шага 4):

```sql
UPDATE public.user_states us
SET new_workspace_id = <id_для_manager>
FROM public.states s
WHERE us.state_id = s.id
  AND us.worker_personal_number = '1003946272'
  AND s.name = 'mhrsd-license-manager-admin';

UPDATE public.user_states us
SET new_workspace_id = <id_для_executive>
FROM public.states s
WHERE us.state_id = s.id
  AND us.worker_personal_number = '1003946272'
  AND s.name = 'mhrsd-license-executive-admin';
```

### Итоговая проверка в `up_permission`

```sql
SELECT us.id, us.state_id, s.name, us.worker_personal_number, us.new_workspace_id
FROM public.user_states us
JOIN public.states s ON s.id = us.state_id
WHERE us.worker_personal_number = '1003946272'
  AND s.name LIKE '%license%'
ORDER BY us.state_id;
```

У всех 4 строк должен быть заполнен `new_workspace_id`.

---

## Шаг 6. Обновление сессии в Unified Portal

1. **Выйдите и заново войдите** в Unified Portal под `1003946272`, чтобы обновился JWT (`up_authorization`).
2. Проверьте список воркспейсов в UI (или запрос `GET /up-establishment/v2/workspaces`) — должны отображаться все 4 воркспейса.
3. Переключитесь в каждый из них и убедитесь, что `/admin/final-license-approval` открывается без `403`.

---

## Приложение: цепочка прохождения Final License

1. **Создание заявки:** только через внешний API SBC (`POST /api/v1/external/clients/licenses/final-requests`) для одобренной Initial-заявки (в течение 180 дней). Начальный статус: `WAITING_FOR_DOCUMENT_REVIEW`.
2. **Employee** (`mhrsd-license-admin`):
   * Видит `WAITING_FOR_DOCUMENT_REVIEW`, `RETURNED_BY_INSPECTOR`
   * **Approve** → `WAITING_FOR_SITE_VISIT`
   * **Return** → `RETURNED_BY_EMPLOYEE` (колбэк `Returned` в SBC)
   * **Reject** → `REJECTED_BY_EMPLOYEE` (колбэк `Rejected` в SBC)
3. **Inspector** (`mhrsd-license-inspector-admin`):
   * Видит `WAITING_FOR_SITE_VISIT`
   * **Approve** (с `siteVisitDate` и опросником) → `WAITING_FOR_MANAGER_APPROVAL`
   * **Return** → `RETURNED_BY_INSPECTOR` (назад Employee, без колбэка в SBC)
   * **Reject** → запрещён (`403`)
4. **Manager** (`mhrsd-license-manager-admin`):
   * Видит `WAITING_FOR_MANAGER_APPROVAL`, `RETURNED_BY_EXECUTIVE`
   * **Approve** → `WAITING_FOR_EXECUTIVE_APPROVAL`
   * **Return** → `RETURNED_BY_MANAGER` (колбэк `Returned` в SBC)
   * **Reject** → `REJECTED_BY_MANAGER` (колбэк `Rejected` в SBC)
5. **Executive** (`mhrsd-license-executive-admin`):
   * Видит `WAITING_FOR_EXECUTIVE_APPROVAL`
   * **Approve** → `APPROVED_LICENSE_ISSUED` (создаётся лицензия, колбэк `BillWaited` в SBC)
   * **Return** → `RETURNED_BY_EXECUTIVE` (назад Manager, без колбэка в SBC)
   * **Reject** → `REJECTED_BY_EXECUTIVE` (колбэк `Rejected` в SBC)
