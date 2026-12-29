from telegram import KeyboardButton, ReplyKeyboardMarkup


def get_main_reply_keyboard() -> ReplyKeyboardMarkup:
    """Повертає мінімальну reply-клавіатуру для медіа-завантажувача."""
    return ReplyKeyboardMarkup(
        [[KeyboardButton("❓ Довідка")]],
        resize_keyboard=True,
    )
