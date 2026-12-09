import apiClient from './client'
import type { AgenticKind, AnimationOptions, Generation, ModelConfig, StylePreset } from '@/types'

export interface SubmitGenerationPayload {
  prompt: string
  negative_prompt?: string
  profile_id?: number | null
  model_config_id?: number | null
  aspect_ratio?: string
  resolution?: string
  output_format?: string
  image_size?: string
  fal_aspect_ratio?: string
  fal_resolution?: string
  google_aspect_ratio?: string
  google_resolution?: string
  width?: number | string | null
  height?: number | string | null
  n_images?: number | null
  seed?: number | string | null
  upscale_model?: string | null
  session_token?: string
  input_images?: File[]
  asset_id?: number | null
  style_id?: string | number | null
  category_ids?: number[]
  fal_params?: Record<string, any>
  generic_params?: Record<string, any>
  /** "image" or "video"; video models require an explicit media type. */
  media_type?: 'image' | 'video'
  /** Clip length in seconds (video models only). */
  duration?: number | null
  /** Whether the provider should synthesize an audio track (video models only). */
  generate_audio?: boolean
  is_agentic?: boolean
  min_images?: number | null
  max_images?: number | null
  llm_model?: string | null
  agentic_kind?: AgenticKind
  animation?: AnimationOptions
}

export interface EnhancePromptPayload {
  prompt: string
  llm_model?: string
  profile_id?: number | null
  image?: File
}


export const generationApi = {
  async submitGeneration(payload: SubmitGenerationPayload): Promise<{ job_id: number; status: string; session_token?: string }> {
    const formData = new FormData()
    formData.append('prompt', payload.prompt)
    if (payload.negative_prompt) formData.append('negative_prompt', payload.negative_prompt)
    if (payload.profile_id != null) formData.append('profile_id', String(payload.profile_id))
    if (payload.model_config_id != null) formData.append('model_config_id', String(payload.model_config_id))
    if (payload.aspect_ratio) formData.append('aspect_ratio', payload.aspect_ratio)
    if (payload.resolution) formData.append('resolution', payload.resolution)
    if (payload.output_format) formData.append('output_format', payload.output_format)
    if (payload.image_size) formData.append('image_size', payload.image_size)
    if (payload.fal_aspect_ratio) formData.append('fal_aspect_ratio', payload.fal_aspect_ratio)
    if (payload.fal_resolution) formData.append('fal_resolution', payload.fal_resolution)
    if (payload.google_aspect_ratio) formData.append('google_aspect_ratio', payload.google_aspect_ratio)
    if (payload.google_resolution) formData.append('google_resolution', payload.google_resolution)
    if (payload.width != null && payload.width !== '') formData.append('width', String(payload.width))
    if (payload.height != null && payload.height !== '') formData.append('height', String(payload.height))
    if (payload.n_images != null) formData.append('n_images', String(payload.n_images))
    if (payload.upscale_model) formData.append('upscale_model', payload.upscale_model)
    if (payload.asset_id != null) formData.append('asset_id', String(payload.asset_id))
    if (payload.seed !== undefined && payload.seed !== null && payload.seed !== '') {
      formData.append('seed', String(payload.seed))
    }
    if (payload.session_token) formData.append('conversation', payload.session_token)
    if (payload.style_id) formData.append('style_id', String(payload.style_id))
    if (payload.category_ids && payload.category_ids.length > 0) {
      payload.category_ids.forEach((id) => formData.append('category_ids', String(id)))
    }
    if (payload.fal_params) formData.append('fal_params_json', JSON.stringify(payload.fal_params))
    if (payload.generic_params) formData.append('generic_params_json', JSON.stringify(payload.generic_params))
    if (payload.media_type) formData.append('media_type', payload.media_type)
    if (payload.duration != null) formData.append('duration', String(payload.duration))
    if (payload.generate_audio != null) formData.append('generate_audio', payload.generate_audio ? 'true' : 'false')
    if (payload.is_agentic) formData.append('is_agentic', 'true')
    if (payload.min_images != null) formData.append('min_images', String(payload.min_images))
    if (payload.max_images != null) formData.append('max_images', String(payload.max_images))
    if (payload.llm_model) formData.append('llm_model', payload.llm_model)
    if (payload.agentic_kind) formData.append('agentic_kind', payload.agentic_kind)
    if (payload.animation) {
      if (payload.animation.loop) formData.append('animation_loop', payload.animation.loop)
      if (payload.animation.frame_ms != null) formData.append('animation_frame_ms', String(payload.animation.frame_ms))
      formData.append('animation_transparent', payload.animation.transparent ? 'true' : 'false')
      if (payload.animation.output) formData.append('animation_output', payload.animation.output)
    }

    if (payload.input_images && payload.input_images.length > 0) {
      payload.input_images.forEach((file) => {
        formData.append('images', file)
      })
    }

    const res = await apiClient.post('/api/generate', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    })
    return res.data
  },

  async getJobStatus(jobId: number): Promise<Generation> {
    const res = await apiClient.get<Generation>(`/api/jobs/${jobId}/status`)
    return res.data
  },

  async getJobsStatus(jobIds: number[]): Promise<{ jobs: Generation[]; missing: number[] }> {
    const res = await apiClient.get<{ jobs: Generation[]; missing: number[] }>('/api/jobs/status', {
      params: { ids: jobIds.join(',') },
    })
    return res.data
  },

  async getQueue(): Promise<{ active: Generation[]; recent: Generation[]; total_active: number }> {
    const res = await apiClient.get<{ active: Generation[]; recent: Generation[]; total_active: number }>('/api/jobs/queue')
    return res.data
  },

  async cancelJob(jobId: number): Promise<{ success: boolean; status?: string; message?: string }> {
    const res = await apiClient.post(`/api/jobs/${jobId}/cancel`)
    return res.data
  },

  async deleteGeneration(jobId: number): Promise<{ success: boolean; job_id?: number; message?: string }> {
    const res = await apiClient.delete<{ success: boolean; job_id?: number; message?: string }>(`/api/generations/${jobId}`)
    return res.data
  },

  async retryJob(jobId: number): Promise<{ job_id: number; status: string }> {
    const res = await apiClient.post(`/api/jobs/${jobId}/retry`)
    return res.data
  },

  /** Remove one frame of an agentic animation; the GIF/WebP is rebuilt. Returns the updated generation. */
  async removeAnimationFrame(jobId: number, assetId: number): Promise<Generation> {
    const res = await apiClient.delete<Generation>(`/api/jobs/${jobId}/frames/${assetId}`)
    return res.data
  },

  /** Reorder frames, toggle disabled frames, and/or change durations; builds GIF/WebP. */
  async updateAnimationFrames(
    jobId: number,
    frames: Array<{ id: number; duration_ms: number | null; disabled?: boolean }>,
    options?: { output?: 'gif' | 'webp'; frame_ms?: number | null }
  ): Promise<Generation> {
    const res = await apiClient.put<Generation>(`/api/jobs/${jobId}/frames`, {
      frames,
      ...(options?.output ? { output: options.output } : {}),
      ...(options?.frame_ms != null ? { frame_ms: options.frame_ms } : {}),
    })
    return res.data
  },

  /** Start regenerating one frame of an agentic animation; poll the job until it is no longer running. */
  async regenerateAnimationFrame(jobId: number, assetId: number): Promise<Generation> {
    const res = await apiClient.post<Generation>(`/api/jobs/${jobId}/frames/${assetId}/regenerate`)
    return res.data
  },

  async upscale(
    assetId: number,
    options?: { provider?: string; model?: string; factor?: number; topaz_model_id?: number; model_id?: number }
  ): Promise<{ job_id: number; status: string }> {
    const res = await apiClient.post(`/api/assets/${assetId}/upscale`, options || {})
    return res.data
  },

  async enhancePrompt(payload: EnhancePromptPayload): Promise<{ enhanced_prompt: string; diff?: string }> {
    const formData = new FormData()
    formData.append('prompt', payload.prompt)
    if (payload.llm_model) formData.append('llm_model', payload.llm_model)
    if (payload.profile_id != null) formData.append('profile_id', String(payload.profile_id))
    if (payload.image) formData.append('image', payload.image)

    const res = await apiClient.post('/api/enhance-prompt', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    })
    return res.data
  },

  async getActiveModelConfigs(): Promise<ModelConfig[]> {
    const res = await apiClient.get<ModelConfig[]>('/api/models/active')
    return res.data
  },

  async getStyles(): Promise<StylePreset[]> {
    const res = await apiClient.get<StylePreset[]>('/api/styles')
    return res.data
  },

  async getUpscaleModels(): Promise<{
    value: string
    label: string
    id?: number
    name?: string
    model_identifier?: string
    is_default?: boolean
  }[]> {
    const res = await apiClient.get<
      {
        value: string
        label: string
        id?: number
        name?: string
        model_identifier?: string
        is_default?: boolean
      }[]
    >('/api/upscale-models')
    return res.data
  },

  async getLlmModels(): Promise<{ id: string; name: string; provider: string; is_default?: boolean }[]> {
    const res = await apiClient.get<{ id: string; name: string; provider: string; is_default?: boolean }[]>('/api/llm-models')
    return res.data
  },
}

