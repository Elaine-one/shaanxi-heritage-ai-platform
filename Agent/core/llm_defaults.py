"""Pure shared provider address registry; no env access or client creation.

只登记已支持厂商的协议端点与合法 provider 名单:模型名无默认值
(``LLM_MODEL`` 必填,见 runtime.model_provider 的配置校验),不得在此
虚构默认模型误导维护者。``custom``/``openai_compatible`` 为通用通道,
端点必须由环境变量显式提供。
"""

PROVIDER_DEFAULTS = {
    'openai': {
        'base_url': 'https://api.openai.com/v1',
    },
    'dashscope': {
        'base_url': 'https://dashscope.aliyuncs.com/compatible-mode/v1',
    },
    'deepseek': {
        'base_url': 'https://api.deepseek.com/v1',
    },
    'zhipu': {
        'base_url': 'https://open.bigmodel.cn/api/paas/v4',
    },
    'moonshot': {
        'base_url': 'https://api.moonshot.cn/v1',
    },
    'ollama': {
        'base_url': 'http://localhost:11434/v1',
    },
    'custom': {
        'base_url': '',
    },
    'openai_compatible': {
        'base_url': '',
    },
}
