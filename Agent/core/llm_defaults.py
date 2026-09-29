"""Pure shared provider address defaults; no env access or client creation."""

PROVIDER_DEFAULTS = {
    'openai': {
        'base_url': 'https://api.openai.com/v1',
        'default_model': 'gpt-4o',
    },
    'dashscope': {
        'base_url': 'https://dashscope.aliyuncs.com/compatible-mode/v1',
        'default_model': 'qwen-plus',
    },
    'deepseek': {
        'base_url': 'https://api.deepseek.com/v1',
        'default_model': 'deepseek-chat',
    },
    'zhipu': {
        'base_url': 'https://open.bigmodel.cn/api/paas/v4',
        'default_model': 'glm-4',
    },
    'moonshot': {
        'base_url': 'https://api.moonshot.cn/v1',
        'default_model': 'moonshot-v1-8k',
    },
    'ollama': {
        'base_url': 'http://localhost:11434/v1',
        'default_model': 'llama3',
    },
    'custom': {
        'base_url': '',
        'default_model': '',
    },
}
