"""Stand-ins for the few Telegram-bot helpers the copied resolvers import."""
from re import match as re_match


class DirectDownloadLinkException(Exception):
    pass


class Config:
    # API keys some resolvers use; empty means "not configured".
    FILELION_API = ""
    STREAMWISH_API = ""


PASSWORD_ERROR_MESSAGE = "This link requires a password. Add it after the link as: link::password"


def is_share_link(url: str):
    return bool(re_match(r"https?:\/\/.+\.gdtot\.\S+|https?:\/\/(filepress|filebee|appdrive|gdflix)\.\S+", url))


def speed_string_to_bytes(size_text: str):
    size_text = size_text.lower()
    for unit, mult in (("k", 1024), ("m", 1048576), ("g", 1073741824), ("t", 1099511627776), ("b", 1)):
        if unit in size_text:
            return float(size_text.split(unit)[0]) * mult
    return 0
