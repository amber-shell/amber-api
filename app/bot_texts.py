"""Bot message texts in two languages (Russian, English).

Code does not build a finished string but passes `Msg(key, **values)`; the language is resolved at send time
(app/notifications.py) per recipient: the choice in Profile (users.language) -> the Telegram language
(users.language_code: ru* - Russian, otherwise English) -> unknown (the user has not visited since languages
appeared) - Russian.
So within one deal the customer may get a message in English and the executor in Russian.

A substitution value may itself be a Msg (e.g. the dispute side label "customer" in either language) - translated into the
same language. New text: add the key here in BOTH languages (tests/test_bot_texts.py checks pairs and placeholders).
"""

LANGS = ("ru", "en")


class Msg:
    """Text key + substitution values. The string is built at send time, in the recipient's language."""
    __slots__ = ("key", "values")

    def __init__(self, key: str, **values):
        self.key = key
        self.values = values

    def __repr__(self) -> str:
        return f"Msg({self.key!r}, {self.values!r})"


def lang_for(language: str | None, language_code: str | None) -> str:
    """Message language for a user: explicit choice -> Telegram language -> Russian (unknown)."""
    if language in LANGS:
        return language
    if language_code:
        return "ru" if language_code.lower().startswith("ru") else "en"
    return "ru"


def render(message, lang: str) -> str:
    """Msg -> string in language lang. A plain string is returned as is (for old code)."""
    if not isinstance(message, Msg):
        return str(message)
    entry = TEXTS[message.key]
    template = entry.get(lang) or entry["ru"]
    values = {k: (render(v, lang) if isinstance(v, Msg) else v) for k, v in message.values.items()}
    return template.format(**values)


# Button captions under messages
BUTTONS = {
    "open_deal": {"ru": "Открыть сделку", "en": "Open the deal"},
    "open_app": {"ru": "Открыть AmberShell", "en": "Open AmberShell"},
    "open_control": {"ru": "Открыть \"Контроль\"", "en": "Open Control"},
}


def button_label(key: str, lang: str) -> str:
    entry = BUTTONS.get(key)
    return (entry.get(lang) or entry["ru"]) if entry else key


TEXTS = {
    # --- substitutions ---
    "side.customer": {"ru": "Заказчик", "en": "The customer"},
    "side.executor": {"ru": "Исполнитель", "en": "The executor"},
    "side.unknown": {"ru": "Сторона", "en": "A side"},
    "side_l.customer": {"ru": "заказчик", "en": "the customer"},
    "side_l.executor": {"ru": "исполнитель", "en": "the executor"},
    "side_l.unknown": {"ru": "сторона", "en": "a side"},
    "side.staff": {"ru": "Сотрудник AmberShell (проверка выплаты)", "en": "AmberShell staff (payout review)"},
    "side_l.staff": {"ru": "сотрудник AmberShell (проверка выплаты)", "en": "AmberShell staff (payout review)"},
    "word.user": {"ru": "Пользователь", "en": "A user"},

    # --- deal actions (TRANSITIONS in main.py; recipients - rule.notify) ---
    "deal.request": {
        "ru": "👤 {name} откликнулся на сделку \"{title}\"",
        "en": "👤 {name} responded to your deal \"{title}\""},
    "deal.accept": {
        "ru": "✅ Заказчик принял вас по \"{title}\". Ждём депозит {amount} USDT (у заказчика {ttl_hours} ч). "
              "Начинайте работу только при статусе \"Деньги внесены\" в AmberShell - скриншоты оплаты ничего не значат.",
        "en": "✅ The customer accepted you for \"{title}\". Waiting for the {amount} USDT deposit "
              "(the customer has {ttl_hours} h). Start work only when the status in AmberShell is \"Funded\" - "
              "payment screenshots mean nothing."},
    "deal.decline": {
        "ru": "❌ Заказчик отклонил отклик по \"{title}\".",
        "en": "❌ The customer declined your response to \"{title}\"."},
    "deal.cancel": {
        "ru": "🚫 Заказчик отменил сделку \"{title}\".",
        "en": "🚫 The customer cancelled the deal \"{title}\"."},
    # GROW-01: deal created by the executor - the executor confirms, declines and cancels before the deposit
    "deal.accept_x": {
        "ru": "✅ Исполнитель подтвердил вас по \"{title}\". Внесите депозит {amount} USDT в течение {ttl_hours} ч - "
              "работа начнётся после статуса \"Деньги внесены\".",
        "en": "✅ The executor confirmed you for \"{title}\". Make the {amount} USDT deposit within {ttl_hours} h - "
              "work starts once the status is \"Funded\"."},
    "deal.decline_x": {
        "ru": "❌ Исполнитель отклонил ваш отклик по \"{title}\".",
        "en": "❌ The executor declined your response to \"{title}\"."},
    "deal.cancel_x": {
        "ru": "🚫 Исполнитель отменил сделку \"{title}\".",
        "en": "🚫 The executor cancelled the deal \"{title}\"."},
    # Spec as a file: caption of the file the bot sends to the chat
    "file.caption": {
        "ru": "📎 ТЗ к сделке \"{title}\" ({number}). Этот файл входит в условия. Отпечаток (SHA-256): {sha256}",
        "en": "📎 Terms file for the deal \"{title}\" ({number}). This file is part of the terms. Fingerprint (SHA-256): {sha256}"},
    "file.analytics": {
        "ru": "📊 Аналитика AmberShell за {date_from} - {date_to}. Только сводные числа, без личных данных.",
        "en": "📊 AmberShell analytics for {date_from} - {date_to}. Aggregated numbers only, no personal data."},
    "file.caption_customer": {
        "ru": "📎 ТЗ клиента к заказу \"{title}\" ({number}). Этот файл входит в условия сделки. Отпечаток (SHA-256): {sha256}",
        "en": "📎 The client's terms file for the order \"{title}\" ({number}). This file is part of the deal terms. Fingerprint (SHA-256): {sha256}"},
    "file.caption_service": {
        "ru": "📎 Об услуге \"{title}\" - подробное описание от исполнителя. Этот файл входит в условия каждого заказа. Отпечаток (SHA-256): {sha256}",
        "en": "📎 About the service \"{title}\" - a detailed description from the executor. This file is part of the terms of every order. Fingerprint (SHA-256): {sha256}"},
    "file.caption_order_about": {
        "ru": "📎 Об услуге - к заказу \"{title}\" ({number}), описание от исполнителя. Этот файл входит в условия сделки. Отпечаток (SHA-256): {sha256}",
        "en": "📎 About the service - for the order \"{title}\" ({number}), a description from the executor. This file is part of the deal terms. Fingerprint (SHA-256): {sha256}"},
    # Addressed deal
    "deal.offer": {
        "ru": "📨 {name} предлагает вам сделку \"{title}\" на {amount} USDT. Откройте её, прочитайте условия и примите "
              "или отклоните.",
        "en": "📨 {name} offers you a deal \"{title}\" for {amount} USDT. Open it, read the terms and accept or decline."},
    "deal.offer_accepted": {
        "ru": "✅ {name} принял условия \"{title}\". Внесите депозит {amount} USDT в течение {ttl_hours} ч - исполнитель "
              "начнёт работу после статуса \"Деньги внесены\".",
        "en": "✅ {name} accepted the terms of \"{title}\". Make the {amount} USDT deposit within {ttl_hours} h - the "
              "executor starts once the status is \"Funded\"."},
    "deal.offer_accepted_x": {
        "ru": "✅ {name} принял условия \"{title}\". Ждём депозит {amount} USDT (у заказчика {ttl_hours} ч). Начинайте "
              "работу только при статусе \"Деньги внесены\".",
        "en": "✅ {name} accepted the terms of \"{title}\". Waiting for the {amount} USDT deposit (the customer has "
              "{ttl_hours} h). Start work only when the status is \"Funded\"."},
    # Service by link
    "svc.order": {
        "ru": "🛒 Новый заказ по услуге \"{title}\" от {name}: вы получите {payout} USDT. "
              "Подтвердите заказ или отклоните его - без подтверждения сделка не начнётся.",
        "en": "🛒 New order for your service \"{title}\" from {name}: you will receive {payout} USDT. "
              "Confirm or decline the order - the deal does not start until you confirm."},
    "deal.cancel_order": {
        "ru": "↩️ {name} отозвал(а) заказ по услуге \"{title}\".",
        "en": "↩️ {name} withdrew the order for your service \"{title}\"."},
    "deal.decline_order": {
        "ru": "❌ Исполнитель отклонил ваш заказ \"{title}\". Деньги не списывались.",
        "en": "❌ The executor declined your order \"{title}\". No money was charged."},
    "deal.reject": {
        "ru": "❌ {name} отклонил вашу сделку \"{title}\".",
        "en": "❌ {name} declined your deal \"{title}\"."},
    "deal.start": {
        "ru": "🚀 Исполнитель приступил к \"{title}\".",
        "en": "🚀 The executor started working on \"{title}\"."},
    "deal.submit": {
        "ru": "📦 Работа по \"{title}\" сдана. Примите её или оспорьте в течение 7 дней, иначе деньги уйдут "
              "исполнителю автоматически.",
        "en": "📦 The work on \"{title}\" has been submitted. Accept it or dispute it within 7 days, otherwise the money "
              "goes to the executor automatically."},
    "deal.approve": {
        "ru": "💰 Заказчик принял работу по \"{title}\". Выплата {payout} USDT в обработке.",
        "en": "💰 The customer accepted the work on \"{title}\". The {payout} USDT payout is being processed."},
    "deal.dispute": {
        "ru": "⚖️ {side} открыл спор по \"{title}\". Сделку рассмотрит арбитр. Причина: {reason}",
        "en": "⚖️ {side} opened a dispute on \"{title}\". An arbiter will review the deal. Reason: {reason}"},
    "deal.extend": {
        "ru": "⏳ Заказчик продлил срок по \"{title}\" на {days} дн. Новый срок: {deadline}.",
        "en": "⏳ The customer extended the deadline for \"{title}\" by {days} d. New deadline: {deadline}."},
    "deal.request_extension": {
        "ru": "🙏 Исполнитель просит продлить срок по \"{title}\" на {days} дн. Причина: {reason}",
        "en": "🙏 The executor asks to extend the deadline for \"{title}\" by {days} d. Reason: {reason}"},
    "deal.approve_extension": {
        "ru": "✅ Заказчик продлил срок по \"{title}\" на {days} дн. по вашей просьбе. Новый срок: {deadline}.",
        "en": "✅ The customer extended the deadline for \"{title}\" by {days} d. as you asked. New deadline: {deadline}."},
    "deal.decline_extension": {
        "ru": "❌ Заказчик отклонил просьбу о продлении срока по \"{title}\".",
        "en": "❌ The customer declined your request to extend the deadline for \"{title}\"."},
    "deal.revision": {
        "ru": "🔁 Заказчик вернул работу по \"{title}\" на доработку ({revision} из {max_revisions}). "
              "Новый срок: {deadline}. Что исправить: {reason}",
        "en": "🔁 The customer returned the work on \"{title}\" for revision ({revision} of {max_revisions}). "
              "New deadline: {deadline}. What to fix: {reason}"},
    "deal.withdraw": {
        "ru": "↩️ Исполнитель отказался от сделки \"{title}\". Все {amount} USDT возвращаются вам.",
        "en": "↩️ The executor withdrew from the deal \"{title}\". All {amount} USDT are being returned to you."},
    "deal.staff_cancelled": {
        "ru": "🚫 Сделка \"{title}\" отменена сотрудником AmberShell: её условия нарушают правила сервиса "
              "(запрещённые сделки). Если депозит успел прийти, он вернётся заказчику полностью.",
        "en": "🚫 The deal \"{title}\" was cancelled by AmberShell staff: its terms break the service rules "
              "(prohibited deals). If a deposit had already arrived, it will be returned to the customer in full."},
    "deal.payout_rejected": {
        "ru": "⚖️ Выплата по \"{title}\" остановлена после проверки безопасности, сделка передана арбитру. Деньги в "
              "смарт-контракте. Добавьте в сделке пояснения и доказательства - арбитр решит, кому они достанутся.",
        "en": "⚖️ The payout for \"{title}\" was stopped after a security review, and the deal was passed to an arbiter. "
              "The money is in the smart contract. Add explanations and evidence in the deal - the arbiter will decide "
              "who gets it."},
    "deal.refund_not_started": {
        "ru": "↩️ Вы не приступили к \"{title}\" за 24 часа после депозита, и заказчик вернул деньги. Сделка закрывается.",
        "en": "↩️ You did not start \"{title}\" within 24 hours of the deposit, so the customer took the money back. "
              "The deal is closing."},
    "deal.request_refund": {
        "ru": "⚠️ Срок по \"{title}\" вышел, заказчик требует вернуть деньги. До {deadline} сдайте работу, согласитесь "
              "на возврат или возразите. Если не ответить - деньги автоматически вернутся заказчику.",
        "en": "⚠️ The deadline for \"{title}\" has passed and the customer requests a refund. Before {deadline} submit "
              "the work, agree to the refund or object. If you do not answer, the money returns to the customer "
              "automatically."},
    "deal.accept_refund": {
        "ru": "↩️ Исполнитель согласился на возврат по \"{title}\". Все {amount} USDT возвращаются вам.",
        "en": "↩️ The executor agreed to the refund for \"{title}\". All {amount} USDT are being returned to you."},
    "deal.object": {
        "ru": "⚖️ Исполнитель возразил против возврата по \"{title}\". Сделку рассмотрит арбитр. Причина: {reason}",
        "en": "⚖️ The executor objected to the refund for \"{title}\". An arbiter will review the deal. Reason: {reason}"},
    "deal.statement": {
        "ru": "📝 {side} добавил заявление в споре по \"{title}\".",
        "en": "📝 {side} added a statement to the dispute on \"{title}\"."},
    "deal.take_case": {
        "ru": "👨‍⚖️ Арбитр взял в работу спор по \"{title}\". Срок рассмотрения: {deadline}.",
        "en": "👨‍⚖️ An arbiter took the dispute on \"{title}\". Review deadline: {deadline}."},
    "deal.extend_review": {
        "ru": "⏳ Арбитр продлил рассмотрение спора по \"{title}\" на {days} дн. Новый срок: {deadline}.",
        "en": "⏳ The arbiter extended the dispute review for \"{title}\" by {days} d. New deadline: {deadline}."},
    "deal.resolve_release": {
        "ru": "⚖️ Арбитр решил спор по \"{title}\" в пользу исполнителя: {payout} USDT выплачиваются исполнителю. "
              "Обоснование: {reason}",
        "en": "⚖️ The arbiter decided the dispute on \"{title}\" for the executor: {payout} USDT are being paid "
              "to the executor. Reasoning: {reason}"},
    "deal.resolve_refund": {
        "ru": "⚖️ Арбитр решил спор по \"{title}\" в пользу заказчика: все {amount} USDT возвращаются заказчику. "
              "Обоснование: {reason}",
        "en": "⚖️ The arbiter decided the dispute on \"{title}\" for the customer: all {amount} USDT are being returned "
              "to the customer. Reasoning: {reason}"},

    # --- payout and refund completed (simulate stub and worker) ---
    "pay.released_executor": {
        "ru": "✅ \"{title}\": {payout} USDT отправлены на ваш кошелёк.",
        "en": "✅ \"{title}\": {payout} USDT sent to your wallet."},
    "pay.released_customer": {
        "ru": "✅ Сделка \"{title}\" завершена.",
        "en": "✅ The deal \"{title}\" is completed."},
    "pay.refunded_customer": {
        "ru": "↩️ \"{title}\": деньги возвращены на ваш кошелёк.",
        "en": "↩️ \"{title}\": the money was returned to your wallet."},
    "pay.refunded_executor": {
        "ru": "Сделка \"{title}\" закрыта, деньги возвращены заказчику.",
        "en": "The deal \"{title}\" is closed, the money was returned to the customer."},

    # --- deadlines and automatic actions (timeouts loop) ---
    "time.deposit_timeout": {
        "ru": "⌛ Депозит по \"{title}\" не внесён вовремя, сделка отменена.",
        "en": "⌛ The deposit for \"{title}\" was not made in time, the deal is cancelled."},
    "time.review_reminder": {
        "ru": "⏰ По \"{title}\" осталось меньше суток на приёмку. Иначе деньги будут выплачены исполнителю автоматически.",
        "en": "⏰ Less than a day left to review \"{title}\". Otherwise the money will be paid to the executor automatically."},
    "time.work_3d": {
        "ru": "⏰ До срока по \"{title}\" осталось меньше 3 дней (срок: {deadline}).",
        "en": "⏰ Less than 3 days left until the deadline for \"{title}\" ({deadline})."},
    "time.work_1d": {
        "ru": "⏰ До срока по \"{title}\" осталось меньше суток (срок: {deadline}). Сдайте работу или попросите продление.",
        "en": "⏰ Less than a day left until the deadline for \"{title}\" ({deadline}). Submit the work or ask for an "
              "extension."},
    "time.work_expired": {
        "ru": "⌛ Срок по \"{title}\" истёк. Сдайте работу как можно скорее или попросите продление.",
        "en": "⌛ The deadline for \"{title}\" has passed. Submit the work as soon as possible or ask for an extension."},
    "time.work_expired_customer": {
        "ru": "⌛ Срок работы по \"{title}\" истёк, работа не сдана. Вы можете продлить срок или потребовать возврат "
              "в сделке.",
        "en": "⌛ The work deadline for \"{title}\" has passed and the work is not submitted. You can extend the deadline "
              "or request a refund in the deal."},
    "time.start_reminder": {
        "ru": "⏰ По \"{title}\" деньги внесены, а вы ещё не нажали \"Приступить\". Осталось меньше 6 часов ({deadline}) - "
              "потом заказчик сможет вернуть деньги.",
        "en": "⏰ The money for \"{title}\" is deposited, but you haven't tapped \"Start\" yet. Less than 6 hours left "
              "({deadline}) - after that the customer can take the money back."},
    "time.start_expired_customer": {
        "ru": "⌛ Исполнитель не приступил к \"{title}\" за 24 часа. Можете вернуть деньги кнопкой в сделке - сразу, без "
              "спора - или подождать, если договорились.",
        "en": "⌛ The executor didn't start \"{title}\" within 24 hours. You can take the money back with the button in the "
              "deal - right away, no dispute - or wait if you agreed."},
    "time.start_expired_executor": {
        "ru": "⌛ Вы не приступили к \"{title}\" за 24 часа. Теперь заказчик может вернуть деньги. Если работаете - "
              "нажмите \"Приступить\".",
        "en": "⌛ You didn't start \"{title}\" within 24 hours. The customer can now take the money back. If you are "
              "working - tap \"Start\"."},
    "time.refund_reminder": {
        "ru": "⏰ По \"{title}\" до автоматического возврата денег заказчику осталось меньше 12 часов ({deadline}). "
              "Сдайте работу, согласитесь на возврат или возразите.",
        "en": "⏰ Less than 12 hours left before the money for \"{title}\" is automatically returned to the customer "
              "({deadline}). Submit the work, agree to the refund or object."},
    "time.auto_refund_customer": {
        "ru": "↩️ Исполнитель не ответил за 48 часов. Все {amount} USDT по \"{title}\" возвращаются вам.",
        "en": "↩️ The executor did not answer within 48 hours. All {amount} USDT for \"{title}\" are being returned to you."},
    "time.auto_refund_executor": {
        "ru": "⌛ Вы не ответили на требование возврата по \"{title}\" за 48 часов. Деньги возвращаются заказчику.",
        "en": "⌛ You did not answer the refund request for \"{title}\" within 48 hours. The money is being returned to "
              "the customer."},
    "time.dispute_overdue": {
        "ru": "⌛ Срок рассмотрения спора по \"{title}\" ({number}) истёк. Решите спор или продлите рассмотрение.",
        "en": "⌛ The review deadline for the dispute on \"{title}\" ({number}) has passed. Decide the dispute or extend "
              "the review."},
    "time.dispute_overdue_free": {
        "ru": "⌛ Срок рассмотрения спора по \"{title}\" ({number}) истёк. Решите спор или продлите рассмотрение. "
              "Дело ещё никто не взял.",
        "en": "⌛ The review deadline for the dispute on \"{title}\" ({number}) has passed. Decide the dispute or extend "
              "the review. Nobody has taken the case yet."},
    "time.dispute_soon": {
        "ru": "⏰ До конца срока рассмотрения спора по \"{title}\" ({number}) меньше 3 дней ({deadline}). "
              "Решите спор или продлите рассмотрение.",
        "en": "⏰ Less than 3 days left to review the dispute on \"{title}\" ({number}), until {deadline}. "
              "Decide the dispute or extend the review."},
    "time.dispute_soon_free": {
        "ru": "⏰ До конца срока рассмотрения спора по \"{title}\" ({number}) меньше 3 дней ({deadline}). "
              "Решите спор или продлите рассмотрение. Дело ещё никто не взял.",
        "en": "⏰ Less than 3 days left to review the dispute on \"{title}\" ({number}), until {deadline}. "
              "Decide the dispute or extend the review. Nobody has taken the case yet."},
    "time.auto_approve_customer": {
        "ru": "⌛ Срок приёмки \"{title}\" истёк, работа принята автоматически.",
        "en": "⌛ The review period for \"{title}\" has expired, the work was accepted automatically."},
    "time.auto_approve_executor": {
        "ru": "💰 \"{title}\" принята автоматически. Выплата {payout} USDT в обработке.",
        "en": "💰 \"{title}\" was accepted automatically. The {payout} USDT payout is being processed."},
    "dev.funded": {
        "ru": "💰 Депозит по \"{title}\" внесён, можно приступать.",
        "en": "💰 The deposit for \"{title}\" is made, you can start."},

    # --- disputes and arbiters ---
    "arb.new_dispute": {
        "ru": "⚖️ Новый спор по \"{title}\" ({number}, {amount} USDT): открыл {side}. Возьмите дело в разделе \"Арбитраж\".",
        "en": "⚖️ New dispute on \"{title}\" ({number}, {amount} USDT): opened by {side}. Take the case in Arbitration."},
    "arb.statement": {
        "ru": "📝 {side} добавил заявление в споре по \"{title}\".",
        "en": "📝 {side} added a statement to the dispute on \"{title}\"."},
    "arb.taken_over": {
        "ru": "ℹ️ Владелец забрал себе спор по \"{title}\".",
        "en": "ℹ️ The owner took over the dispute on \"{title}\"."},
    "arb.assigned": {
        "ru": "👨‍⚖️ Вам передан спор по \"{title}\" ({number}). Срок рассмотрения: {deadline}.",
        "en": "👨‍⚖️ The dispute on \"{title}\" ({number}) was assigned to you. Review deadline: {deadline}."},
    "arb.reassigned": {
        "ru": "ℹ️ Спор по \"{title}\" передан другому арбитру.",
        "en": "ℹ️ The dispute on \"{title}\" was assigned to another arbiter."},
    "arb.question": {
        "ru": "❓ Арбитр задал вопрос по спору \"{title}\": {text}\n\nОтветьте заявлением в сделке (вопрос добавил вам "
              "одно заявление сверх лимита).",
        "en": "❓ The arbiter asked a question about the dispute on \"{title}\": {text}\n\nAnswer with a statement in the "
              "deal (the question gave you one extra statement)."},

    # --- staff roles ---
    "staff.welcome_arbiter": {
        "ru": "👨‍⚖️ Вам дали роль арбитра AmberShell. Споры - в разделе \"Арбитраж\" (главная или профиль).",
        "en": "👨‍⚖️ You are now an AmberShell arbiter. Disputes are in Arbitration (Home or Profile)."},
    "staff.welcome_dispatcher": {
        "ru": "🛰 Вам дали роль диспетчера AmberShell. Технические проблемы с деньгами и сейфами - в разделе \"Контроль\" "
              "(главная или профиль).",
        "en": "🛰 You are now an AmberShell dispatcher. Money and escrow problems are in Control (Home or Profile)."},
    "staff.bye_arbiter": {
        "ru": "ℹ️ Роль арбитра AmberShell с вас снята.",
        "en": "ℹ️ Your AmberShell arbiter role was removed."},
    "staff.welcome_deputy": {
        "ru": "🛡 Вам дали роль доверенного лица владельца AmberShell. Если владелец недоступен и что-то идёт не так "
              "(странные выплаты, подозрение на взлом), вы можете включить \"Паузу выплат\": \"Контроль\" → \"Защита выплат\". "
              "Снять паузу может только владелец.",
        "en": "🛡 You are now the AmberShell owner's trusted person. If the owner is unavailable and something goes wrong "
              "(strange payouts, a suspected breach), you can turn on the payout pause: Control → Payout protection. "
              "Only the owner can lift it."},
    "staff.welcome_analyst": {
        "ru": "📊 Вам дали роль аналитика AmberShell. Раздел \"Аналитика\" - на главной и в профиле: пользователи, сделки, "
              "обороты, выручка и расходы. Только сводные числа, без личных данных.",
        "en": "📊 You were given the AmberShell analyst role. The \"Analytics\" section is on the home screen and in your profile: "
              "users, deals, turnover, revenue and costs. Aggregated numbers only, no personal data."},
    "staff.bye_analyst": {
        "ru": "ℹ️ Роль аналитика AmberShell с вас снята.",
        "en": "ℹ️ Your AmberShell analyst role was removed."},
    "staff.bye_deputy": {
        "ru": "ℹ️ Роль доверенного лица AmberShell с вас снята.",
        "en": "ℹ️ Your AmberShell trusted person role was removed."},
    "ctl.pause_by_deputy": {
        "ru": "⏸ {name} (доверенное лицо) включил(а) \"Паузу выплат\": \"{note}\". Выплаты стоят, пока вы не снимете паузу "
              "в \"Контроле\".",
        "en": "⏸ {name} (trusted person) turned on the payout pause: \"{note}\". Payouts stay paused until you lift it "
              "in Control."},
    "staff.bye_dispatcher": {
        "ru": "ℹ️ Роль диспетчера AmberShell с вас снята.",
        "en": "ℹ️ Your AmberShell dispatcher role was removed."},
    "staff.case_freed": {
        "ru": "⚖️ Спор по \"{title}\" освободился (арбитр снят). Возьмите дело в разделе \"Арбитраж\".",
        "en": "⚖️ The dispute on \"{title}\" is free again (its arbiter was removed). Take the case in Arbitration."},

    # --- watcher: deposit ---
    "watch.deposit_executor": {
        "ru": "💰 Депозит по \"{title}\" внесён: {amount} USDT заморожены в смарт-контракте. Нажмите \"Приступить\" "
              "в течение 24 часов - иначе заказчик сможет вернуть деньги. Срок сдачи: {deadline}.",
        "en": "💰 The deposit for \"{title}\" is made: {amount} USDT are locked in the smart contract. Tap \"Start\" "
              "within 24 hours - otherwise the customer can take the money back. Deadline: {deadline}."},
    "watch.deposit_customer": {
        "ru": "💰 Депозит по \"{title}\" получен и заморожен в смарт-контракте.",
        "en": "💰 Your deposit for \"{title}\" was received and is locked in the smart contract."},

    # --- worker: returning extra money ---
    "work.wrong_amount": {
        "ru": "↩️ По \"{title}\" пришло {amount} USDT вместо {expected} - мы вернули их на ваш кошелёк. "
              "Внесите ровно {expected} USDT кнопкой депозита в приложении.",
        "en": "↩️ {amount} USDT arrived for \"{title}\" instead of {expected} - we returned them to your wallet. "
              "Deposit exactly {expected} USDT with the deposit button in the app."},
    "work.closed_return": {
        "ru": "↩️ На смарт-контракт закрытой сделки \"{title}\" пришло {amount} USDT - мы вернули их на ваш кошелёк.",
        "en": "↩️ {amount} USDT arrived at the smart contract of the closed deal \"{title}\" - we returned them to your "
              "wallet."},
    "work.after_cancel": {
        "ru": "↩️ По \"{title}\" депозит пришёл уже после отмены - возвращаем его полностью.",
        "en": "↩️ The deposit for \"{title}\" arrived after the cancellation - we are returning it in full."},
    "work.payout_review": {
        "ru": "🛡 Выплата по \"{title}\" проходит дополнительную проверку безопасности - сотрудник AmberShell подтвердит "
              "её вручную. Деньги в безопасности в смарт-контракте, ничего делать не нужно.",
        "en": "🛡 The payout for \"{title}\" is going through an extra security check - an AmberShell staff member will "
              "confirm it manually. The money is safe in the smart contract, nothing to do on your side."},

    # --- deposit delivery (relay_deposit) failed ---
    "dep.stale": {
        "ru": "⚠️ Депозит по \"{title}\" не отправлен: после подписи с кошелька была другая операция, и подпись "
              "больше не действует. Откройте сделку и подпишите депозит ещё раз.",
        "en": "⚠️ The deposit for \"{title}\" was not sent: your wallet made another transaction after signing, so the "
              "signature is no longer valid. Open the deal and sign the deposit again."},
    "dep.no_funds": {
        "ru": "⚠️ Депозит по \"{title}\" не отправлен: на кошельке не хватает USDT. Пополните кошелёк и подпишите "
              "депозит ещё раз.",
        "en": "⚠️ The deposit for \"{title}\" was not sent: there is not enough USDT in your wallet. Top it up and sign "
              "the deposit again."},
    "dep.expired": {
        "ru": "⚠️ Подпись депозита по \"{title}\" устарела и не была отправлена. Откройте сделку и подпишите ещё раз.",
        "en": "⚠️ The deposit signature for \"{title}\" expired and was not sent. Open the deal and sign again."},
    "dep.failed": {
        "ru": "⚠️ Депозит по \"{title}\" не дошёл до смарт-контракта сделки. Если USDT списались с кошелька, "
              "они вернутся автоматически. Откройте сделку и подпишите депозит ещё раз.",
        "en": "⚠️ The deposit for \"{title}\" did not reach the deal's smart contract. If USDT left your wallet, they will be "
              "returned automatically. Open the deal and sign the deposit again."},

    # --- test tUSDT (faucet, dev environment only) ---
    "faucet.done": {
        "ru": "🧪 На ваш кошелёк зачислено {amount} tUSDT - тестовые деньги для сделок на dev-стенде AmberShell. "
              "Настоящей ценности у них нет.",
        "en": "🧪 {amount} tUSDT have arrived in your wallet - test money for deals on the AmberShell dev stand. "
              "They have no real value."},

    # --- Control ---
    "ctl.digest": {
        "ru": "📋 Контроль AmberShell: открытых проблем - {open} (новых за сутки - {new}, критичных - {critical}, "
              "никто не взял - {unassigned}).",
        "en": "📋 AmberShell Control: {open} open problems ({new} new in the last day, {critical} critical, "
              "{unassigned} not taken)."},
    "ctl.digest_auto": {
        "ru": "📋 Контроль AmberShell: открытых проблем - {open} (новых за сутки - {new}, критичных - {critical}, "
              "никто не взял - {unassigned}). Система сама разобрала за сутки: {auto}.",
        "en": "📋 AmberShell Control: {open} open problems ({new} new in the last day, {critical} critical, "
              "{unassigned} not taken). Handled by the system in the last day: {auto}."},
    "ctl.urgent_emergency_low": {
        "ru": "🚨 Срочно: до аварийного срока сейфа спорной сделки меньше 7 дней - продление не дошло до сейфа? "
              "Подробности - в разделе \"Контроль\".",
        "en": "🚨 Urgent: less than 7 days left until the emergency deadline of a disputed deal's escrow - did the "
              "extension not reach the escrow? Details are in Control."},
    "ctl.urgent_deploy_daily_limit": {
        "ru": "🚨 Срочно: за сутки создано слишком много сейфов - новые \"Принято\" отклоняются (защита от выкачивания "
              "газа). Проверьте в \"Контроле\", не атака ли это; потолок - переменная DEPLOYS_PER_DAY.",
        "en": "🚨 Urgent: too many escrows created in the last day - new acceptances are being rejected (gas-drain "
              "protection). Check \"Control\" for an attack; the cap is the DEPLOYS_PER_DAY variable."},
    "ctl.urgent_operator_low_balance": {
        "ru": "🚨 Срочно: на кошельке оператора заканчиваются GRAM на газ - пополните, иначе выплаты встанут. "
              "Подробности - в разделе \"Контроль\".",
        "en": "🚨 Urgent: the operator wallet is running out of GRAM for gas - top it up, otherwise payouts will stop. "
              "Details are in Control."},
    "ctl.urgent_backend_silent": {
        "ru": "🚨 Срочно: сервер AmberShell (веб-API) не отмечается больше 5 минут - приложение может не работать. "
              "Проверьте контейнер backend.",
        "en": "🚨 Urgent: the AmberShell server (web API) has not checked in for over 5 minutes - the app may be down. "
              "Check the backend container."},
    "ctl.urgent_worker_silent": {
        "ru": "🚨 Срочно: воркер-оператор не отмечается больше 5 минут - выплаты, возвраты и создание сейфов стоят. "
              "Проверьте контейнер operator.",
        "en": "🚨 Urgent: the operator worker has not checked in for over 5 minutes - payouts, refunds and escrow "
              "creation are stuck. Check the operator container."},
    "ctl.urgent_watcher_silent": {
        "ru": "🚨 Срочно: наблюдатель не отмечается больше 5 минут - депозиты не замечаются. Проверьте контейнер watcher.",
        "en": "🚨 Urgent: the watcher has not checked in for over 5 minutes - deposits are not being noticed. "
              "Check the watcher container."},
    "ctl.urgent_aml_red": {
        "ru": "🚨 AML-проверка: в сделке кошелёк из списка мошенников или санкций. Откройте \"Контроль\".",
        "en": "🚨 AML check: a deal involves a wallet flagged as scam or sanctioned. Open Control."},
    "ctl.urgent_backup_stale": {
        "ru": "💾 Свежей резервной копии базы нет: сервис бэкапов не работает или не настроен. Откройте \"Контроль\".",
        "en": "💾 There is no fresh database backup: the backup service is down or not configured. Open Control."},
    "ctl.urgent_prohibited_words_severe": {
        "ru": "🚨 В условиях новой сделки - слова из самой тяжёлой категории запрещённых (дети, сексуальные услуги, "
              "терроризм). Проверьте сделку в \"Контроле\".",
        "en": "🚨 A new deal's terms contain words from the most serious prohibited category (minors, sexual services, "
              "terrorism). Check the deal in Control."},
    "ctl.urgent_payout_review": {
        "ru": "🛡 Выплата исполнителю ждёт подтверждения: есть признаки, которые стоит проверить. Откройте \"Контроль\".",
        "en": "🛡 A payout to an executor is waiting for confirmation: there are signs worth checking. Open Control."},
    "ctl.urgent_emergency_moved": {
        "ru": "🚨 Срочно: аварийный срок сейфа сдвинут дальше, чем ставила платформа. Возможно, украден ключ оператора "
              "или арбитра. Подробности - в \"Контроле\"; поставьте выплаты на паузу и проверьте ключи.",
        "en": "🚨 Urgent: an escrow's emergency deadline was moved further than the platform set it. The operator or "
              "arbiter key may be stolen. Details in Control; pause payouts and check the keys."},
    "ctl.urgent_safety_limit": {
        "ru": "🚨 Срочно: сработал предохранитель - слишком много выплат или возвратов за короткое время. Воркер "
              "поставил выплаты на паузу, деньги остаются в сейфах. Проверьте в \"Контроле\", что происходит; снять паузу "
              "может владелец.",
        "en": "🚨 Urgent: the safety limit tripped - too many payouts or refunds in a short time. The worker paused "
              "payouts; the money stays in the escrows. Check \"Control\" to see what is happening; only the owner can "
              "resume."},
}
