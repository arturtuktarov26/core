from shared.schemas import DialogStep

GREETING_PHRASE = (
    "Здравствуйте! Единая диспетчерская служба Липецкой области. "
    "Расскажите, пожалуйста, по какому вопросу вы звоните."
)
ADDRESS_PHRASE = "По какому адресу возникла проблема? Назовите населённый пункт, улицу и номер дома."
ADDRESS_LANDMARK_PHRASE = "Назовите ближайший ориентир, если точный адрес неизвестен."
ADDRESS_CONFIRM_PHRASE = "Я правильно услышала адрес: {addr}?"
NAME_PROMPT_PHRASE = "Как к вам обращаться? Если не хотите представляться, скажите «пропустить»."
FINISHED_PHRASE = "Спасибо. Ваше обращение принято в обработку."
TRANSFER_TO_OPERATOR_PHRASE = "Соединяю вас с оператором."

SILENCE_REPLY_MAP = {
    DialogStep.WHAT_HAPPENED: "Повторите, пожалуйста, по какому вопросу вы звоните.",
    DialogStep.ADDRESS: ADDRESS_PHRASE,
    DialogStep.CONFIRM_ADDRESS: "Подтвердите адрес или назовите правильный.",
    DialogStep.NAME: NAME_PROMPT_PHRASE,
}

CORRECT_ADDRESS = "Назовите, пожалуйста, правильный адрес."
FULL_ADDRESS = "Назовите, пожалуйста, правильный адрес полностью."
GOODBYE = "Спасибо. До свидания!"
REPEAT_CLARIFICATION = "Повторить номер и статус заявки? Скажите да или нет."

# Only complete, caller-independent utterances. Keep the greeting first for warmup.
CACHEABLE_PHRASES = (
    GREETING_PHRASE,
    ADDRESS_PHRASE,
    NAME_PROMPT_PHRASE,
    FINISHED_PHRASE,
    TRANSFER_TO_OPERATOR_PHRASE,
    ADDRESS_LANDMARK_PHRASE,
    CORRECT_ADDRESS,
    FULL_ADDRESS,
    SILENCE_REPLY_MAP[DialogStep.WHAT_HAPPENED],
    SILENCE_REPLY_MAP[DialogStep.CONFIRM_ADDRESS],
    GOODBYE,
    REPEAT_CLARIFICATION,
)
