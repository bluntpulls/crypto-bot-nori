from aiogram.fsm.state import State, StatesGroup


class SendStates(StatesGroup):
    choosing_asset = State()
    choosing_network = State()
    choosing_recipient = State()
    entering_address = State()
    entering_amount = State()
    confirming = State()


class ReceiveStates(StatesGroup):
    choosing_asset = State()
    choosing_network = State()


class CheckStates(StatesGroup):
    choosing_asset = State()
    choosing_network = State()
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
