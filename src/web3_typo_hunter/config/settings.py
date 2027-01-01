#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
配置文件 - 存储项目的各种全局配置参数
"""

import os
from typing import List, Dict, Any

# 项目基础路径
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 项目根目录：config/ -> web3_typo_hunter/ -> src/ -> <repo root>
PROJECT_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

# 存储根：默认在项目根下；部署时（只读系统根的 systemd/容器）用环境变量
# 指到一个服务用户可写的目录。
DATA_ROOT = os.getenv("TYPOMASTER_DATA_DIR") or os.path.join(PROJECT_ROOT, "data")

# 结果存储路径。默认 <repo>/results；部署（只读系统根）用
# TYPOMASTER_RESULTS_DIR 指到可写位置。
RESULTS_DIR = (
    os.getenv("TYPOMASTER_RESULTS_DIR")
    or os.path.join(PROJECT_ROOT, "results")
)

# 仓库存储路径
REPOS_DIR = os.getenv("TYPOMASTER_REPOS_DIR") or os.path.join(DATA_ROOT, "repos")

# GitHub API 设置
GITHUB_API_BASE_URL = "https://api.github.com"
GITHUB_API_HEADERS = {
    "Accept": "application/vnd.github.v3+json"
}

# Web3术语白名单 - 避免误报
WEB3_TERMS: List[str] = [
    "ethereum", "solidity", "blockchain", "defi", "nft", "dao", "web3", "dapp", "dapps", 
    "metamask", "wallet", "wallets", "token", "tokens", "protocol", "mainnet", "testnet",
    "erc20", "erc721", "erc1155", "evm", "gas", "gwei", "wei", "eth", "bnb", "sol",
    "smart contract", "truffle", "hardhat", "ganache", "openzeppelin", "chainlink",
    "uniswap", "aave", "compound", "staking", "yield", "farming", "mining", "miner", "miners",
    "consensus", "block", "blocks", "tx", "txs", "transaction", "transactions",
    "ledger", "merkle", "ipfs", "filecoin", "arweave", "decentralized", "centralized",
    "public key", "private key", "signature", "hash", "hashing", "cryptography",
]

# Web3相关主题
WEB3_TOPICS: List[str] = [
    "blockchain", "web3", "ethereum", "solidity", "smart-contract", 
    "defi", "nft", "dao", "cryptocurrency", "token"
]

# 支持的文件扩展名
SUPPORTED_EXTENSIONS: List[str] = [
    '.md', '.txt', '.js', '.ts', '.jsx', '.tsx', '.sol', 
    '.py', '.html', '.css', '.json', '.yml', '.yaml'
]

# 默认查询参数
DEFAULT_SEARCH_PARAMS = {
    "days": 30,
    "min_stars": 100,
    "limit": 50
}

# 确保目录存在。部署里系统根常是只读的（systemd ProtectSystem=strict），
# 这些目录应由部署预建；建不出来时只告警，不要让整个包在 import 阶段崩掉。
for _dir in (RESULTS_DIR, REPOS_DIR):
    try:
        os.makedirs(_dir, exist_ok=True)
    except OSError as _exc:
        import warnings as _w

        _w.warn(f"数据目录不可写，请由部署预建: {_dir} ({_exc})", RuntimeWarning)