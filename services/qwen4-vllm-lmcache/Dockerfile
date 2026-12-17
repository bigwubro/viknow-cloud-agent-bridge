# vllm/vllm-openai:qwen4 ships the LMCacheMPConnector glue but not the lmcache package.
# lmcache 0.5.1 (the version the vLLM recipe names) has no Python 3.14 wheel; 0.5.9 is the
# first stable release that does, and its connector advertises hybrid (GDN + QSA) support.
ARG BASE=vllm/vllm-openai:qwen4
FROM ${BASE}
ARG LMCACHE_VERSION=0.5.9
ARG PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple
RUN uv pip install --system -i "${PIP_INDEX}" "lmcache==${LMCACHE_VERSION}" \
 && python3 -c "from vllm.distributed.kv_transfer.kv_connector.v1.lmcache_mp_connector import LMCacheMPConnector as C; from vllm.distributed.kv_transfer.kv_connector.v1.base import supports_hma; assert supports_hma(C), C; print('LMCacheMPConnector', C.__module__)"
