"""Task creation state handlers."""

import asyncio
from datetime import datetime, timedelta, timezone
from aiogram.types import Message
from aiogram.fsm.context import FSMContext

from bot import router
from states.recipient_states import RecipientState
from composition.container import container
from models.task import TaskCreate
from core.exceptions import ModelKeyRefused
from core.logging import get_logger
from helpers.error_messages import ErrorMessages

logger = get_logger(__name__)


@router.message(RecipientState.waiting_for_task)
async def handle_task_creation(message: Message, state: FSMContext):
    """Handle task creation with recipient system."""
    user_id = message.from_user.id
    task_description = message.text.strip()
    
    if not task_description:
        await message.reply("❌ Task description cannot be empty. Please enter a description:", disable_web_page_preview=True)
        return
    
    try:
        state_data = await state.get_data()
        selected_recipients = state_data.get('selected_recipients', [])
        
        # Parse task description using AI to extract task details and timing
        from composition.initialization import services
        parsing_service = services.get_parsing_service()
        
        try:
            # Get user info for proper parsing context
            recipient_service = container.recipient_service()
            user_prefs = recipient_service.get_user_preferences(user_id)
            owner_name = user_prefs.owner_name if user_prefs else "User"
            location = user_prefs.location if user_prefs else None
            
            # Use the proper parsing method that handles time correctly
            parsed_task_dict = await asyncio.to_thread(
                parsing_service.parse_content_to_task,
                task_description,
                owner_name=owner_name,
                location=location,
                user_id=user_id
            )
            
            if parsed_task_dict:
                task_data = TaskCreate(**parsed_task_dict)
            else:
                raise Exception("Parsing returned None")
                
        except ModelKeyRefused:
            raise
        except Exception as e:
            logger.warning(f"Failed to parse task description '{task_description}' for user {user_id}: {e}")
            # Fallback: all tasks without time go to tomorrow 9AM UTC
            tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
            task_data = TaskCreate(
                title=task_description[:100],
                description=task_description,
                due_time=tomorrow.replace(hour=9, minute=0, second=0, microsecond=0).isoformat()
            )
        
        # Get recipients for the task
        recipient_service = container.recipient_service()
        if selected_recipients:
            # Use selected recipients
            recipients = []
            for recipient_id in selected_recipients:
                recipient = recipient_service.get_recipient_by_id(user_id, int(recipient_id))
                if recipient and recipient.enabled:
                    recipients.append(recipient)
        else:
            # Use all enabled recipients
            recipients = recipient_service.get_enabled_recipients(user_id)
        
        if not recipients:
            await message.reply(
                ErrorMessages.NO_RECIPIENTS_SETUP_HELP,
                disable_web_page_preview=True
            )
            await state.clear()
            return
        
        # Create the task
        task_service = container.recipient_task_service()
        recipient_ids = [r.id for r in recipients]
        result = await asyncio.to_thread(
            task_service.create_task_for_recipients,
            user_id=user_id,
            title=task_data.title,
            description=task_data.description,
            due_time=task_data.due_time,
            specific_recipients=recipient_ids,
            chat_id=message.chat.id,
            message_id=message.message_id
        )
        
        # Extract ServiceResult components
        success = result.success
        feedback = result.message
        actions = result.data
        
        # Clear state
        await state.clear()
        
        # Send response
        from helpers.task_responses import handle_task_creation_response
        await handle_task_creation_response(message, success, feedback, actions)
        
    except ModelKeyRefused as refusal:
        await message.reply(f"❌ {refusal}", disable_web_page_preview=True)
        await state.clear()
    except Exception as e:
        logger.error(f"Failed to create task for user {user_id}: {e}")
        await message.reply("❌ Error creating task. Please try again.", disable_web_page_preview=True)
        await state.clear()
