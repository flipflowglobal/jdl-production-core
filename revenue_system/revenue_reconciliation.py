#!/usr/bin/env python3
# ════════════════════════════════════════════════════════════════════════════
# REVENUE RECONCILIATION ENGINE
# Compares on-chain AureonPayProcessor balances vs SQLite .db records
# Projects: D.L, Aureon, FlipFlow, NEXUS-ARB
# ════════════════════════════════════════════════════════════════════════════

import os
import sqlite3
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Tuple, Optional
from dataclasses import dataclass, asdict
from web3 import Web3
import logging

# Optional .env loading for standalone deployments. Exported variables win over
# file values; the canonical engine config (~/jdl/.env) is the default source.
try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - minimal installs keep working
    load_dotenv = None
else:
    _env_file = os.environ.get("JDL_ENV_FILE") or str(Path.home() / "jdl" / ".env")
    if Path(_env_file).is_file():
        load_dotenv(_env_file, override=False, interpolate=False)


def _env_first(*names: str, default: str = "") -> str:
    """First non-empty environment value among `names`, else `default`."""
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return default


# ─────────────────────────────────────────────────────────────────────────
# CONFIGURATION
# ─────────────────────────────────────────────────────────────────────────

@dataclass
class ChainConfig:
    """RPC & contract config per chain"""
    name: str
    rpc_url: str
    contract_address: str
    usdc_address: str
    usdt_address: str
    dai_address: str

# Contract addresses default to empty: there is no deployed receiver until
# `jdl deploy receiver` returns one, and a placeholder 0x string must never be
# reconciled as if it were a real holder. Set <CHAIN>_CONTRACT_ADDRESS (or
# FLASH_CONTRACT_ADDRESS for Arbitrum) in the environment/.env.
CHAINS = {
    'ethereum': ChainConfig(
        name='ethereum',
        rpc_url=_env_first('ETH_RPC_URL', 'ETHEREUM_RPC_URL',
                           default='https://ethereum-rpc.publicnode.com'),
        contract_address=_env_first('ETHEREUM_CONTRACT_ADDRESS', 'ETH_CONTRACT_ADDRESS'),
        usdc_address='0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48',
        usdt_address='0xdAC17F958D2ee523a2206206994597C13D831ec7',
        dai_address='0x6B175474E89094C44Da98b954EedeAC495271d0F'
    ),
    'arbitrum': ChainConfig(
        name='arbitrum',
        rpc_url=_env_first('ARB_RPC_URL', 'ARBITRUM_RPC_URL', 'RPC_URL',
                           default='https://arb1.arbitrum.io/rpc'),
        contract_address=_env_first('ARBITRUM_CONTRACT_ADDRESS', 'FLASH_CONTRACT_ADDRESS',
                                    'CONTRACT_ADDRESS'),
        # Native USDC (the engine's loan asset), not bridged USDC.e.
        usdc_address='0xaf88d065e77c8cC2239327C5EDb3A432268e5831',
        usdt_address='0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9',
        dai_address='0xDA10009cbd5D07dd0CeCc66161FC93D7c9000da1'
    ),
    'optimism': ChainConfig(
        name='optimism',
        rpc_url=_env_first('OPTIMISM_RPC_URL', 'OP_RPC_URL',
                           default='https://mainnet.optimism.io'),
        contract_address=_env_first('OPTIMISM_CONTRACT_ADDRESS', 'OP_CONTRACT_ADDRESS'),
        usdc_address='0x7F5c764cBc14f9669B88837ca1490cCa17c31607',
        usdt_address='0x94b008aA00579c1307B0EF2c499aD98a8ce58e58',
        dai_address='0xDA10009cbd5D07dd0CeCc66161FC93D7c9000da1'
    ),
    'base': ChainConfig(
        name='base',
        rpc_url=_env_first('BASE_RPC_URL', default='https://mainnet.base.org'),
        contract_address=_env_first('BASE_CONTRACT_ADDRESS'),
        usdc_address='0x833589fCD6eDb6E08f4c7C32D4f71b1566469C3D',
        usdt_address='0xfDE4C96c8593536E31F26E3DafDA059b4d4F6C00',
        dai_address='0x50c5725949A6F0c72E6C4a641F14122319E23344'
    ),
    'polygon': ChainConfig(
        name='polygon',
        rpc_url=_env_first('POLYGON_RPC_URL',
                           default='https://polygon-bor-rpc.publicnode.com'),
        contract_address=_env_first('POLYGON_CONTRACT_ADDRESS'),
        usdc_address='0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174',
        usdt_address='0xc2132D05D31c914a87C6611C10748AEb04B58e8F',
        dai_address='0x8f3Cf7ad23Cd3CaDbD9735AFF958023D60d965Da'
    ),
    'bsc': ChainConfig(
        name='bsc',
        rpc_url=_env_first('BSC_RPC_URL', 'BNB_RPC_URL',
                           default='https://bsc-dataseed.bnbchain.org'),
        contract_address=_env_first('BSC_CONTRACT_ADDRESS'),
        usdc_address='0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d',
        usdt_address='0x55d398326f99059fF775485246999027B3197955',
        dai_address='0x1AF3DBc2B77b9D2Ae9D8F98c6FBB7eD63a5e8b2d'
    )
}

# Logging is configured by the executable entry point, never at import time.
logger = logging.getLogger(__name__)


def configure_logging() -> None:
    """Install the CLI logging format (stdout, INFO)."""
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s | %(levelname)-8s | %(message)s',
        force=True,
    )

# ─────────────────────────────────────────────────────────────────────────
# ERC20 ABI (minimal for balanceOf)
# ─────────────────────────────────────────────────────────────────────────
ERC20_ABI = json.loads('''
[
    {
        "constant": true,
        "inputs": [{"name": "_owner", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "balance", "type": "uint256"}],
        "type": "function"
    },
    {
        "constant": true,
        "inputs": [],
        "name": "decimals",
        "outputs": [{"name": "", "type": "uint8"}],
        "type": "function"
    }
]
''')

# ─────────────────────────────────────────────────────────────────────────
# RECONCILIATION ENGINE
# ─────────────────────────────────────────────────────────────────────────

class RevenueReconciler:
    """Reconcile on-chain balances with .db records"""
    
    def __init__(self, db_path: str):
        db = Path(db_path)
        if not db.is_file():
            raise FileNotFoundError(f"revenue database not found: {db_path}")
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.results = []
    
    def get_on_chain_balance(self, chain: str, token_address: str,
                             holder: Optional[str] = None) -> Tuple[Optional[float], Optional[int]]:
        """
        Fetch token balance held by `holder` (default: the chain's configured
        contract) on `chain`.

        Returns:
            (balance_in_human_units, decimals), or (None, None) when the holder
            is not configured, the RPC is unreachable, or the token call fails.
            A missing reading is never reported as a zero balance.
        """
        cfg = CHAINS.get(chain)
        holder = (holder or (cfg.contract_address if cfg else "")).strip()
        if not cfg or not holder or holder == '0x' or not Web3.is_address(holder):
            logger.warning(f"[{chain}] Holder address not configured or invalid, skipping on-chain check")
            return None, None
        if Web3.to_checksum_address(holder) == Web3.to_checksum_address('0x' + '0' * 40):
            logger.warning(f"[{chain}] Holder is the zero address, skipping on-chain check")
            return None, None

        try:
            w3 = Web3(Web3.HTTPProvider(cfg.rpc_url, request_kwargs={'timeout': 10}))
            if not w3.is_connected():
                logger.error(f"[{chain}] Failed to connect to RPC: {cfg.rpc_url}")
                return None, None

            token_contract = w3.eth.contract(
                address=Web3.to_checksum_address(token_address),
                abi=ERC20_ABI
            )

            # Get decimals; 18 is the ERC-20 default only if the call reverts.
            try:
                decimals = token_contract.functions.decimals().call()
            except Exception as exc:
                logger.warning(
                    f"[{chain}] decimals() failed for {token_address}: {exc}; assuming 18"
                )
                decimals = 18

            # Get balance
            balance_wei = token_contract.functions.balanceOf(
                Web3.to_checksum_address(holder)
            ).call()

            balance_units = balance_wei / (10 ** decimals)
            logger.info(f"[{chain}] On-chain balance: {balance_units} ({token_address[:8]}...)")

            return balance_units, decimals

        except Exception as e:
            logger.error(f"[{chain}] Failed to fetch on-chain balance: {e}")
            return None, None
    
    def get_db_recorded_amount(self, project: str, chain: str, token: str) -> Optional[float]:
        """Sum of successful withdrawals for token from .db.

        Returns:
            The recorded total, or None when the query fails. A failed query is
            reported as unknown, never as a zero balance — zero would look like
            a real mismatch against an on-chain balance.
        """
        try:
            c = self.conn.cursor()
            c.execute("""
                SELECT COALESCE(SUM(amount), 0) as total
                FROM withdrawals
                WHERE project=? AND chain=? AND token=? AND status='success'
            """, (project, chain, token))
            
            row = c.fetchone()
            total = float(row['total']) if row else 0.0
            logger.info(f"[{project}/{chain}] DB recorded withdrawals: {total} {token}")
            return total
            
        except sqlite3.Error as e:
            logger.error(f"Failed to query .db for {project}/{chain}/{token}: {e}")
            return None
    
    def reconcile_chain(self, project: str, chain: str, contract_addr: str) -> Dict:
        """
        Reconcile a single chain
        Returns: {token: {on_chain, db_recorded, discrepancy, status}}
        """
        logger.info(f"\n{'='*70}")
        logger.info(f"Reconciling [{project}] on [{chain}]")
        logger.info(f"Contract: {contract_addr}")
        logger.info(f"{'='*70}")
        
        cfg = CHAINS.get(chain)
        if not cfg:
            logger.error(f"Chain {chain} not configured")
            return {}
        contract_addr = (contract_addr or cfg.contract_address or '').strip()
        if not contract_addr or contract_addr == '0x' or not Web3.is_address(contract_addr):
            logger.warning(
                f"[{chain}] No valid contract address configured "
                f"(set {chain.upper()}_CONTRACT_ADDRESS or FLASH_CONTRACT_ADDRESS) — skipping"
            )
            return {}

        results_by_token = {}

        # Check USDC, USDT, DAI
        for token_name, token_addr in [
            ('USDC', cfg.usdc_address),
            ('USDT', cfg.usdt_address),
            ('DAI', cfg.dai_address)
        ]:
            on_chain_balance, decimals = self.get_on_chain_balance(chain, token_addr, contract_addr)
            if on_chain_balance is None:
                logger.warning(f"[{chain}] {token_name}: no on-chain reading — not recording a reconciliation row")
                continue
            db_recorded = self.get_db_recorded_amount(project, chain, token_name)
            if db_recorded is None:
                logger.warning(
                    f"[{chain}] {token_name}: DB total unavailable — not recording a "
                    f"reconciliation row"
                )
                continue
            discrepancy = on_chain_balance - db_recorded
            
            status = 'balanced' if abs(discrepancy) < 0.01 else 'discrepancy'
            
            results_by_token[token_name] = {
                'on_chain_balance': on_chain_balance,
                'db_recorded': db_recorded,
                'discrepancy': discrepancy,
                'status': status,
                'token_address': token_addr
            }
            
            # Log to reconciliation_log table
            try:
                c = self.conn.cursor()
                c.execute("""
                    INSERT INTO reconciliation_log
                    (project, chain, contract_address, token, on_chain_balance, 
                     db_recorded_amount, discrepancy, reconciliation_status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    project, chain, contract_addr, token_name,
                    on_chain_balance, db_recorded, discrepancy, status
                ))
                self.conn.commit()
            except sqlite3.Error as e:
                logger.error(f"Failed to insert reconciliation log: {e}")
            
            # Print result
            logger.info(f"\n  {token_name}:")
            logger.info(f"    On-chain:     ${on_chain_balance:.4f}")
            logger.info(f"    DB Recorded:  ${db_recorded:.4f}")
            logger.info(f"    Discrepancy:  ${discrepancy:+.4f}  [{status.upper()}]")
            
            if status == 'discrepancy':
                logger.warning(f"    ⚠️  MISMATCH DETECTED")
        
        return results_by_token
    
    def generate_summary_report(self) -> Optional[str]:
        """Generate a human-readable summary, or None when the views are missing.

        Returning None (instead of an empty string) lets the caller avoid
        writing an empty report that would look like a successful run.
        """
        try:
            c = self.conn.cursor()
            c.execute("SELECT * FROM vw_profit_by_chain ORDER BY total_net_profit DESC")
            rows = c.fetchall()
            
            report = "\n" + "="*80 + "\n"
            report += "REVENUE SUMMARY BY CHAIN\n"
            report += "="*80 + "\n"
            report += f"{'Project':<15} {'Chain':<12} {'Trades':<8} {'Gross':<12} {'Gas':<10} {'Net':<12} {'SR%':<6}\n"
            report += "-"*80 + "\n"
            
            for row in rows:
                report += f"{row['project']:<15} {row['chain']:<12} {row['total_trades']:<8} "
                report += f"${row['total_gross_profit']:<11.2f} ${row['total_gas_spent']:<9.2f} "
                report += f"${row['total_net_profit']:<11.2f} {row['success_rate_pct']:<5.1f}%\n"
            
            report += "="*80 + "\n"
            
            # Global totals
            c.execute("SELECT * FROM vw_all_projects_total")
            totals = c.fetchall()
            
            report += "\nGLOBAL TOTALS (All Projects)\n"
            report += "-"*80 + "\n"
            
            for row in totals:
                report += f"Project: {row['project']}\n"
                report += f"  Total Trades:        {row['total_trades']}\n"
                report += f"  Total Gross Profit:  ${row['total_gross_profit']:.2f}\n"
                report += f"  Total Gas Spent:     ${row['total_gas_spent']:.2f}\n"
                report += f"  Total Net Profit:    ${row['total_net_profit']:.2f}\n"
                report += f"  Total Withdrawn:     ${row['total_withdrawn']:.2f}\n"
                report += f"  Success Rate:        {row['successful_trades']}/{row['total_trades']}\n\n"
            
            return report
            
        except sqlite3.Error as e:
            logger.error(f"Failed to generate report: {e}")
            return None
    
    def export_reconciliation_json(self, output_file: str) -> bool:
        """Export reconciliation results as JSON.

        Returns:
            True when the file was written; False when the database read or the
            file write failed (already logged).
        """
        try:
            c = self.conn.cursor()
            c.execute("SELECT * FROM reconciliation_log ORDER BY created_at DESC LIMIT 100")
            rows = c.fetchall()
            
            data = []
            for row in rows:
                data.append({
                    'project': row['project'],
                    'chain': row['chain'],
                    'contract': row['contract_address'],
                    'token': row['token'],
                    'on_chain_balance': row['on_chain_balance'],
                    'db_recorded': row['db_recorded_amount'],
                    'discrepancy': row['discrepancy'],
                    'status': row['reconciliation_status'],
                    'timestamp': row['created_at']
                })
            
            with open(output_file, 'w') as f:
                json.dump(data, f, indent=2)
            
            logger.info(f"\nReconciliation exported to: {output_file}")
            return True
            
        except (sqlite3.Error, OSError) as e:
            logger.error(f"Failed to export reconciliation: {e}")
            return False
    
    def close(self):
        """Close database connection"""
        self.conn.close()

# ─────────────────────────────────────────────────────────────────────────
# MAIN EXECUTION
# ─────────────────────────────────────────────────────────────────────────

def main(db_path: str, chains: List[str] = None, projects: List[str] = None) -> int:
    """
    Run reconciliation for all projects/chains.

    Returns:
        Process exit code: 0 when reconciliation and both report files were
        written, 1 when the database is missing or a report could not be
        produced.
    
    Usage:
        python3 revenue_reconciliation.py ~/dl.2/data/aureon.db
        python3 revenue_reconciliation.py ~/dl.2/data/aureon.db --chains arbitrum optimism
        python3 revenue_reconciliation.py ~/dl.2/data/aureon.db --projects Aureon FlipFlow
    """
    db_path = os.path.expanduser(db_path)
    if not os.path.isfile(db_path):
        logger.error(f"Database not found: {db_path}")
        return 1

    logger.info(f"Starting revenue reconciliation from: {db_path}")
    
    reconciler = RevenueReconciler(db_path)
    
    try:
        # Determine which projects to check
        if not projects:
            c = reconciler.conn.cursor()
            c.execute("SELECT DISTINCT project FROM flash_trades")
            projects = [row[0] for row in c.fetchall()]
        
        if not projects:
            logger.warning("No projects found in database")
            return 0
        
        # Determine which chains to check
        if not chains:
            chains = list(CHAINS.keys())
        
        logger.info(f"Projects to reconcile: {projects}")
        logger.info(f"Chains to reconcile: {chains}")
        
        # Run reconciliation per project/chain
        for project in projects:
            for chain in chains:
                cfg = CHAINS.get(chain)
                if not cfg:
                    logger.error(f"[{project}/{chain}] Unknown chain, skipping")
                    continue
                
                reconciler.reconcile_chain(project, chain, cfg.contract_address)
        
        # Generate reports
        report = reconciler.generate_summary_report()
        if report is None:
            logger.error("Reconciliation report unavailable — not writing an empty report")
            return 1
        logger.info(report)
        
        # Save reports beside the database, preserving its directory and name.
        db = Path(db_path)
        report_file = db.with_name(f"{db.stem}_reconciliation_report.txt")
        json_file = db.with_name(f"{db.stem}_reconciliation.json")
        
        try:
            report_file.write_text(report, encoding='utf-8')
        except OSError as e:
            logger.error(f"Failed to write report {report_file}: {e}")
            return 1
        logger.info(f"Report saved to: {report_file}")
        
        if not reconciler.export_reconciliation_json(str(json_file)):
            return 1
        return 0
        
    finally:
        reconciler.close()

if __name__ == '__main__':
    import argparse
    
    parser = argparse.ArgumentParser(description='Revenue Reconciliation Engine')
    parser.add_argument('db_path', help='Path to SQLite database (.db file)')
    parser.add_argument('--chains', nargs='+', help='Chains to reconcile (default: all)')
    parser.add_argument('--projects', nargs='+', help='Projects to reconcile (default: all in .db)')
    
    args = parser.parse_args()
    configure_logging()
    sys.exit(main(args.db_path, args.chains, args.projects))
