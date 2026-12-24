"""Settings input state handlers."""

import asyncio

from aiogram.types import Message
from aiogram.fsm.context import FSMContext

from bot import router
from states.recipient_states import RecipientState
from keyboards.recipient import get_back_to_settings_keyboard
from composition.container import container
from core.logging import get_logger

logger = get_logger(__name__)

LOCATION_TIMEOUT_SECONDS = 60


@router.message(RecipientState.waiting_for_owner_name)
async def handle_owner_name_input(message: Message, state: FSMContext):
    """Handle owner name input."""
    user_id = message.from_user.id
    logger.info(f"Handle owner name input triggered for user {user_id}, message: '{message.text}'")
    owner_name = message.text.strip()
    
    if not owner_name:
        await message.reply("❌ Name cannot be empty. Please enter your name:", disable_web_page_preview=True)
        return
    
    try:
        recipient_service = container.recipient_service()
        logger.info(f"Attempting to update owner name for user {user_id} to '{owner_name}'")
        success = recipient_service.update_owner_name(user_id, owner_name)
        logger.info(f"Update owner name result: {success}")
        
        if success:
            await state.clear()
            keyboard = get_back_to_settings_keyboard()
            await message.reply(
                f"✅ *Name Updated*\n\n"
                f"Your name has been set to: {owner_name}",
                reply_markup=keyboard,
                parse_mode='Markdown',
                disable_web_page_preview=True
            )
        else:
            await message.reply("❌ Failed to update name. Please try again.", disable_web_page_preview=True)
        
        await state.clear()
        
    except Exception as e:
        logger.error(f"Failed to update owner name for user {user_id}: {e}")
        await message.reply("❌ Error updating name. Please try again.", disable_web_page_preview=True)
        await state.clear()


@router.message(RecipientState.waiting_for_anki_deck)
async def handle_anki_deck_input(message: Message, state: FSMContext):
    """Handle Anki deck name input."""
    user_id = message.from_user.id
    deck_name = (message.text or "").strip()

    if not deck_name:
        await message.reply("❌ Deck name cannot be empty. Please enter a deck name:", disable_web_page_preview=True)
        return

    try:
        recipient_service = container.recipient_service()
        success = recipient_service.update_anki_deck_name(user_id, deck_name)

        if success:
            await state.clear()
            keyboard = get_back_to_settings_keyboard()
            await message.reply(
                f"✅ Anki Deck Updated\n\n"
                f"New flashcards will import into: {deck_name}",
                reply_markup=keyboard,
                parse_mode=None,  # a deck name may contain any character
                disable_web_page_preview=True
            )
        else:
            await message.reply("❌ Failed to update deck name. Please try again.", disable_web_page_preview=True)
        await state.clear()

    except Exception as e:
        logger.error(f"Failed to update anki deck name for user {user_id}: {e}")
        await message.reply("❌ Error updating deck name. Please try again.", disable_web_page_preview=True)
        await state.clear()


@router.message(RecipientState.waiting_for_location)
async def handle_location_input(message: Message, state: FSMContext):
    """Handle location input."""
    user_id = message.from_user.id
    location = message.text.strip()
    
    if not location:
        await message.reply("❌ Location cannot be empty. Please enter your location:", disable_web_page_preview=True)
        return
    
    try:
        recipient_service = container.recipient_service()
        # The time zone lookup calls the model, so it must not run on the event loop.
        success = await asyncio.wait_for(
            asyncio.to_thread(recipient_service.update_location, user_id, location), LOCATION_TIMEOUT_SECONDS
        )
        
        if success:
            await state.clear()
            keyboard = get_back_to_settings_keyboard()
            await message.reply(
                f"✅ *Location Updated*\n\n"
                f"Your location has been set to: {location}\n\n"
                f"This will be used for timezone handling in task scheduling.",
                reply_markup=keyboard,
                parse_mode='Markdown',
                disable_web_page_preview=True
            )
        else:
            await message.reply("❌ I could not find the time zone of that place. Please try the nearest big city.", disable_web_page_preview=True)
        
        await state.clear()
        
    except Exception as e:
        logger.error(f"Failed to update location for user {user_id}: {e}")
        await message.reply("❌ Error updating location. Please try again.", disable_web_page_preview=True)
        await state.clear()