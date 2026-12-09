"""User-scoped, bounded monitoring for automatic enrichment."""
from fastapi import Query
from pydantic import BaseModel, Field

from audio_analysis import AudioAnalysis


class RetryInput(BaseModel):
    user_id: str = Field(min_length=1,max_length=64)
    track_id: str | None = Field(default=None,min_length=1,max_length=64)


def install_audio_analysis_routes(app,store,catalogue,pipeline):
    analysis = AudioAnalysis(store,catalogue)
    app.state.audio_analysis = analysis
    pipeline.audio_analysis = analysis

    @app.get('/api/audio-analysis')
    def status(user_id: str, page: int = Query(1,ge=1),
               page_size: int = Query(50,ge=1,le=200),
               status: str = 'all', q: str = Query('',max_length=200)):
        return analysis.page(user_id,page=page,page_size=page_size,status=status,q=q)

    @app.post('/api/audio-analysis/retry')
    async def retry(data: RetryInput):
        return analysis.retry(data.user_id,data.track_id)

    return analysis
