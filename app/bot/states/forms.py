from aiogram.fsm.state import State, StatesGroup


class SendStates(StatesGroup):
    choosing_wallet = State()
    choosing_asset = State()
    choosing_network = State()
    choosing_recipient = State()
    entering_address = State()
    entering_amount = State()
    reviewing_quote = State()
    entering_withdrawal_pin = State()


class SecurityStates(StatesGroup):
    entering_pin_create = State()
    entering_pin_create_confirm = State()
    entering_pin_reset_old = State()
    entering_pin_reset_new = State()
    entering_pin_reset_confirm = State()


class WalletImportStates(StatesGroup):
    choosing_network = State()
    entering_private_key = State()


class AddressBookStates(StatesGroup):
    choosing_network = State()
    choosing_asset = State()
    entering_name = State()
    entering_address = State()
    choosing_recipient = State()
    renaming = State()
    editing_address = State()
    searching = State()


class ReceiveStates(StatesGroup):
    choosing_asset = State()
    choosing_network = State()
    choosing_wallet = State()


class CheckStates(StatesGroup):
    choosing_asset = State()
    choosing_network = State()
    choosing_wallet = State()
    entering_amount = State()
    restrictions = State()
    entering_password = State()
    entering_username = State()
    entering_activations = State()
    entering_note = State()
    entering_chat = State()
    confirming = State()
    claim_password = State()


class InvoiceStates(StatesGroup):
    choosing_asset = State()
    choosing_network = State()
    entering_amount = State()
    confirming = State()
