"""Small user-scoped API for individual name decisions."""
from typing import Literal
import asyncio

from fastapi import Query
from pydantic import BaseModel, Field

from language_review import LanguageReview


class RefreshInput(BaseModel):
    user_id: str = Field(min_length=1, max_length=64)


class DecisionInput(RefreshInput):
    revision: str = Field(min_length=1, max_length=128)
    action: Literal['approve', 'reject', 'retry']


def install_language_review_routes(app, store, catalogue, albums):
    review = LanguageReview(store, catalogue)
    app.state.language_review = review

    @app.get('/api/catalogue/language-changes')
    def page(user_id: str, status: str = 'waiting', page: int = Query(1, ge=1),
             page_size: int = Query(50, ge=1, le=200), q: str = Query('', max_length=200)):
        return review.page(user_id, status=status, page=page, page_size=page_size, q=q)

    @app.post('/api/catalogue/language-changes/refresh')
    async def refresh(data: RefreshInput):
        albums.require_migration_complete()
        return await review.start_refresh(data.user_id)

    @app.post('/api/catalogue/language-changes/{change_id}/decision')
    async def decision(change_id: str, data: DecisionInput):
        albums.require_migration_complete()
        result = await asyncio.to_thread(review.decide, data.user_id, change_id, data.revision, data.action)
        review.wake.set()
        return result

    return review
