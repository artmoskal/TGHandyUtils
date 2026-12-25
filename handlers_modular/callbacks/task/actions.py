"""Task action callback handlers."""

import asyncio
from aiogram.types import CallbackQuery
from aiogram.fsm.context import FSMContext

from bot import router
from composition.container import container
from core.logging import get_logger
from models.task import TaskCreate
from helpers.error_messages import ErrorMessages

logger = get_logger(__name__)


@router.callback_query(lambda c: c.data == "cancel_task")
async def cancel_task(callback_query: CallbackQuery, state: FSMContext):
    """Cancel task creation."""
    await state.clear()
    # Add back to menu button after cancellation
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    back_keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🏠 Back to Menu", callback_data="back_to_menu")]
    ])
    
    await callback_query.message.edit_text(
        "❌ Task creation cancelled.", 
        reply_markup=back_keyboard,
        disable_web_page_preview=True
    )
    await callback_query.answer()


@router.callback_query(lambda c: c.data.startswith("add_shared_task_"))
async def add_shared_task(callback_query: CallbackQuery, state: FSMContext):
    """Handle adding task to shared recipient."""
    try:
        # Extract recipient ID from callback data
        recipient_id = int(callback_query.data.replace("add_shared_task_", ""))
        user_id = callback_query.from_user.id
        
        # Get the last created task ID from the database
        task_repo = container.task_repository()
        # This is a simplification - ideally we'd store task_id in state or message
        user_tasks = await asyncio.to_thread(task_repo.get_by_user, user_id)
        
        if not user_tasks:
            await callback_query.answer("❌ No tasks found to add to shared recipient")
            return
        
        # Get the most recently created task (last in the list by ID)
        task_id = max(user_tasks, key=lambda t: t.id).id
        
        # Add task to shared recipient
        task_service = container.recipient_task_service()
        result = await asyncio.to_thread(
            task_service.add_task_to_recipient, user_id, task_id, recipient_id
        )

        if result.success:
            await callback_query.answer(f"✅ {result.message}")
            # Update the message to show the task was added
            current_text = callback_query.message.text or ""
            updated_text = current_text + f"\n\n✅ {result.message}"
            
            # Remove the button that was just clicked from the message
            from keyboards.recipient import get_post_task_actions_keyboard
            if callback_query.message.reply_markup:
                # Get current actions and remove the clicked one
                current_keyboard = callback_query.message.reply_markup
                actions = {'add_actions': []}
                
                for row in current_keyboard.inline_keyboard:
                    for button in row:
                        if button.callback_data != callback_query.data and button.callback_data.startswith("add_shared_task_"):
                            actions['add_actions'].append({
                                'text': button.text,
                                'callback_data': button.callback_data
                            })
                
                # Update message with reduced keyboard
                if actions['add_actions']:
                    new_keyboard = get_post_task_actions_keyboard(actions)
                else:
                    # No more shared recipients to add, remove keyboard
                    new_keyboard = None
                    
                await callback_query.message.edit_text(
                    updated_text,
                    reply_markup=new_keyboard,
                    disable_web_page_preview=True,
                    parse_mode='Markdown'
                )
        else:
            await callback_query.answer(f"❌ {result.message}")
            
    except Exception as e:
        logger.error(f"Error adding shared task: {e}")
        await callback_query.answer("❌ Error adding task to shared recipient")


@router.callback_query(lambda c: c.data == "transcribe_confirm")
async def confirm_transcription(callback_query: CallbackQuery, state: FSMContext):
    """Handle transcription confirmation."""
    try:
        data = await state.get_data()
        transcribed_text = data.get('transcribed_text')
        user_full_name = data.get('user_full_name', callback_query.from_user.full_name)
        user_id = callback_query.from_user.id
        
        if not transcribed_text:
            await callback_query.answer("❌ No transcription data found")
            return
        
        # Process the transcribed text as a regular message
        await callback_query.message.edit_text("✅ Creating task from voice message...", disable_web_page_preview=True)
        
        # Check if user has platforms configured
        recipient_service = container.recipient_service()
        recipients = recipient_service.get_enabled_recipients(user_id)
        
        if not recipients:
            # Add navigation for no recipients error
            from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
            error_keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🎯 Add Recipients", callback_data="show_recipients")],
                [InlineKeyboardButton(text="🏠 Back to Menu", callback_data="back_to_menu")]
            ])
            
            await callback_query.message.edit_text(
                ErrorMessages.NO_RECIPIENTS_SETUP_HELP,
                reply_markup=error_keyboard,
                disable_web_page_preview=True
            )
            await state.clear()
            return
        
        # Get user preferences
        user_prefs = recipient_service.get_user_preferences(user_id)
        owner_name = user_prefs.owner_name if user_prefs else "User"
        location = user_prefs.location if user_prefs else None
        
        # Parse the transcribed text to create a proper task
        from composition.initialization import services
        parsing_service = services.get_parsing_service()
        
        parsed_task_dict = await asyncio.to_thread(
            parsing_service.parse_content_to_task,
            transcribed_text,
            owner_name=owner_name,
            location=location,
            user_id=user_id
        )
        
        if parsed_task_dict:
            # Use parsed data but keep original text as description
            task_service = container.recipient_task_service()
            result = await asyncio.to_thread(
                task_service.create_task_for_recipients,
                user_id=user_id,
                title=parsed_task_dict['title'],
                description=transcribed_text,  # Keep full transcribed text
                due_time=parsed_task_dict['due_time'],
                specific_recipients=None,  # Use default recipients
                chat_id=callback_query.message.chat.id,
                message_id=callback_query.message.message_id
            )
            
            # Extract ServiceResult components
            success = result.success
            feedback = result.message
            actions = result.data
        else:
            # Fallback if parsing fails
            from datetime import datetime, timezone, timedelta
            tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
            due_time = tomorrow.replace(hour=9, minute=0, second=0, microsecond=0).isoformat()
            
            task_service = container.recipient_task_service()
            result = await asyncio.to_thread(
                task_service.create_task_for_recipients,
                user_id=user_id,
                title=transcribed_text[:100],  # Truncate for title
                description=transcribed_text,
                due_time=due_time,
                specific_recipients=None,
                chat_id=callback_query.message.chat.id,
                message_id=callback_query.message.message_id
            )
            
            # Extract ServiceResult components
            success = result.success
            feedback = result.message
            actions = result.data
        
        # Clear state and reset voice processing flag
        await state.clear()
        
        # Reset voice processing flag
        from handlers_modular.message.threading_handler import voice_processing, _message_threads_lock
        with _message_threads_lock:
            voice_processing[user_id] = False
        
        # Send response
        from helpers.task_responses import handle_task_creation_response
        await handle_task_creation_response(callback_query.message, success, feedback, actions)
        
    except Exception as e:
        logger.error(f"Error confirming transcription: {e}", exc_info=True)
        await callback_query.answer("❌ Error processing transcription")
        await state.clear()
        # Otherwise the bot keeps skipping this user's text messages.
        from handlers_modular.message.threading_handler import voice_processing
        voice_processing[callback_query.from_user.id] = False
        # Show error to user
        await callback_query.message.edit_text(
            f"❌ Error creating task: {str(e)}", 
            disable_web_page_preview=True
        )


@router.callback_query(lambda c: c.data == "transcribe_cancel")
async def cancel_transcription(callback_query: CallbackQuery, state: FSMContext):
    """Handle transcription cancellation."""
    await state.clear()
    
    # Reset voice processing flag
    from handlers_modular.message.threading_handler import voice_processing, _message_threads_lock
    user_id = callback_query.from_user.id
    with _message_threads_lock:
        voice_processing[user_id] = False
    # Add back to menu button after cancellation
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    back_keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🏠 Back to Menu", callback_data="back_to_menu")]
    ])
    
    await callback_query.message.edit_text(
        "❌ Voice message transcription cancelled.", 
        reply_markup=back_keyboard,
        disable_web_page_preview=True
    )
    await callback_query.answer()


@router.callback_query(lambda c: c.data.startswith("add_task_to_"))
async def handle_add_task_to_recipient(callback_query: CallbackQuery):
    """Handle adding task to additional recipient."""
    try:
        # Parse recipient_id and task_id from callback data
        data_parts = callback_query.data.replace("add_task_to_", "").split("_")
        if len(data_parts) != 2:
            await callback_query.answer("❌ Invalid data format")
            return
        
        recipient_id, task_id = data_parts
        user_id = callback_query.from_user.id
        
        # Get task service and add task to recipient
        task_service = container.recipient_task_service()
        result = await asyncio.to_thread(
            task_service.add_task_to_recipient,
            user_id=user_id,
            task_id=int(task_id),
            recipient_id=int(recipient_id)
        )

        # Extract ServiceResult components
        success = result.success
        message = result.message

        if success:
            # Get the current task from database to know which recipients were already used
            task_repo = container.task_repository()
            task = await asyncio.to_thread(task_repo.get_by_id, int(task_id))

            # Regenerate actions excluding the newly added recipient
            updated_actions = await asyncio.to_thread(
                task_service._generate_post_task_actions,
                user_id=user_id,
                used_recipients=[],  # Determined from database in the method
                task_id=int(task_id),
                exclude_recipient_ids=[int(recipient_id)]
            )
            
            # If there are still more recipients available, show the updated keyboard
            if updated_actions and (updated_actions.get("add_actions") or updated_actions.get("remove_actions")):
                from keyboards.recipient import get_post_task_actions_keyboard
                updated_keyboard = get_post_task_actions_keyboard(updated_actions)
            else:
                # No more recipients available, just show "Done" button
                from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
                updated_keyboard = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Done", callback_data="task_actions_done")]
                ])
            
            # Update message to show success with updated keyboard
            await callback_query.message.edit_text(
                callback_query.message.text + f"\n\n{message}",
                parse_mode='Markdown',
                reply_markup=updated_keyboard,
                disable_web_page_preview=True
            )
            await callback_query.answer("✅ Task added successfully!")
        else:
            await callback_query.answer(f"❌ {message}")
            
    except Exception as e:
        logger.error(f"Error adding task to recipient: {e}")
        await callback_query.answer("❌ Error adding task")


@router.callback_query(lambda c: c.data.startswith("remove_task_from_"))
async def handle_remove_task_from_recipient(callback_query: CallbackQuery):
    """Handle removing task from a recipient."""
    try:
        # Parse recipient_id and task_id from callback data
        data_parts = callback_query.data.replace("remove_task_from_", "").split("_")
        if len(data_parts) != 2:
            await callback_query.answer("❌ Invalid data format")
            return
        
        recipient_id, task_id = data_parts
        user_id = callback_query.from_user.id
        
        # Get task service and remove task from recipient
        task_service = container.recipient_task_service()
        result = await asyncio.to_thread(
            task_service.remove_task_from_recipient,
            user_id=user_id,
            task_id=int(task_id),
            recipient_id=int(recipient_id)
        )

        # Extract ServiceResult components
        success = result.success
        message = result.message

        if success:
            # Regenerate buttons with the removed recipient available for adding again
            updated_actions = await asyncio.to_thread(
                task_service._generate_post_task_actions,
                user_id=user_id,
                used_recipients=[],  # We don't track used recipients in the current design
                task_id=int(task_id),
                exclude_recipient_ids=[]  # Don't exclude any since we just removed one
            )
            
            # If there are still actions available, show the updated keyboard
            if updated_actions and (updated_actions.get("add_actions") or updated_actions.get("remove_actions")):
                from keyboards.recipient import get_post_task_actions_keyboard
                updated_keyboard = get_post_task_actions_keyboard(updated_actions)
            else:
                # No more actions available, just show "Done" button
                from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
                updated_keyboard = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Done", callback_data="task_actions_done")]
                ])
            
            # Update message to show success with updated keyboard
            await callback_query.message.edit_text(
                callback_query.message.text + f"\n\n{message}",
                parse_mode='Markdown',
                reply_markup=updated_keyboard,
                disable_web_page_preview=True
            )
            await callback_query.answer("✅ Task removed successfully!")
        else:
            await callback_query.answer(f"❌ {message}")
            
    except Exception as e:
        logger.error(f"Error removing task from recipient: {e}")
        await callback_query.answer("❌ Error removing task")


@router.callback_query(lambda c: c.data == "task_actions_done")
async def handle_task_actions_done(callback_query: CallbackQuery):
    """Handle completion of post-task actions."""
    # Remove the keyboard
    await callback_query.message.edit_reply_markup(reply_markup=None)
    await callback_query.answer("✅ Done!")


@router.callback_query(lambda c: c.data.startswith("retry_add_task_to_"))
async def handle_retry_add_task(callback_query: CallbackQuery):
    """Handle retry for failed task addition."""
    try:
        # Parse the original callback data
        original_callback = callback_query.data.replace("retry_", "")
        
        # Re-execute the original add task callback
        await handle_add_task_to_recipient(callback_query)
        
    except Exception as e:
        logger.error(f"Error retrying task addition: {e}")
        await callback_query.answer("❌ Retry failed")


@router.callback_query(lambda c: c.data.startswith("retry_remove_task_from_"))
async def handle_retry_remove_task(callback_query: CallbackQuery):
    """Handle retry for failed task removal."""
    try:
        # Parse the original callback data
        original_callback = callback_query.data.replace("retry_", "")
        
        # Re-execute the original remove task callback
        await handle_remove_task_from_recipient(callback_query)
        
    except Exception as e:
        logger.error(f"Error retrying task removal: {e}")
        await callback_query.answer("❌ Retry failed")
