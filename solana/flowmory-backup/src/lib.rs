//! Store a wallet's encrypted Flowmory backup bytes in Solana accounts.

use solana_program::{
    account_info::AccountInfo,
    entrypoint::ProgramResult,
    hash::hashv,
    program::invoke_signed,
    program_error::ProgramError,
    pubkey::Pubkey,
    sysvar::{rent::Rent, Sysvar},
};
use solana_system_interface::{instruction as system_instruction, program as system_program};

#[cfg(not(feature = "no-entrypoint"))]
solana_program::entrypoint!(process_instruction);

const INDEX_MAGIC: &[u8; 8] = b"FMIX0001";
const MANIFEST_MAGIC: &[u8; 8] = b"FMBK0001";
const INDEX_SEED: &[u8] = b"fm-index";
const MANIFEST_SEED: &[u8] = b"fm-backup";
const SHARD_SEED: &[u8] = b"fm-shard";
const INDEX_BYTES: usize = 64;
const MANIFEST_BYTES: usize = 112;
const CHUNK_BYTES: usize = 896;
const CHUNKS_PER_SHARD: usize = 10;
const SHARD_BYTES: usize = CHUNK_BYTES * CHUNKS_PER_SHARD;
const MAX_PACKAGE_BYTES: usize = 32_768;
const RAW_MESSAGE_CODEC: u8 = 1;
const NO_BACKUP: [u8; 8] = [0; 8];

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
#[repr(u32)]
enum BackupError {
    InitConflict = 1,
    ChunkConflict = 2,
    Incomplete = 3,
    DigestMismatch = 4,
    StaleSequence = 5,
    AlreadyFinalized = 6,
    PendingChanged = 7,
}

impl From<BackupError> for ProgramError {
    fn from(error: BackupError) -> Self {
        Self::Custom(error as u32)
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
struct BackupMetadata {
    id: [u8; 8],
    size: usize,
    digest: [u8; 32],
    codec: u8,
}

impl BackupMetadata {
    fn valid(self) -> bool {
        self.id != NO_BACKUP
            && (1..=MAX_PACKAGE_BYTES).contains(&self.size)
            && self.codec == RAW_MESSAGE_CODEC
    }

    fn chunk_count(self) -> usize {
        self.size.div_ceil(CHUNK_BYTES)
    }

    fn complete_bitmap(self) -> u64 {
        (1 << self.chunk_count()) - 1
    }
}

struct WalletIndex {
    next_sequence: u64,
    latest_sequence: u64,
    latest_id: [u8; 8],
}

impl WalletIndex {
    fn new() -> Self {
        Self {
            next_sequence: 1,
            latest_sequence: 0,
            latest_id: NO_BACKUP,
        }
    }

    fn read(data: &[u8], wallet: &Pubkey) -> Result<Self, ProgramError> {
        if data.len() != INDEX_BYTES || &data[..8] != INDEX_MAGIC || &data[8..40] != wallet.as_ref()
        {
            return Err(ProgramError::InvalidAccountData);
        }
        let index = Self {
            next_sequence: u64::from_le_bytes(bytes_at(data, 40)),
            latest_sequence: u64::from_le_bytes(bytes_at(data, 48)),
            latest_id: bytes_at(data, 56),
        };
        if index.latest_sequence >= index.next_sequence
            || (index.latest_sequence == 0) != (index.latest_id == NO_BACKUP)
        {
            return Err(ProgramError::InvalidAccountData);
        }
        Ok(index)
    }

    fn write(&self, data: &mut [u8], wallet: &Pubkey) {
        data[..8].copy_from_slice(INDEX_MAGIC);
        data[8..40].copy_from_slice(wallet.as_ref());
        data[40..48].copy_from_slice(&self.next_sequence.to_le_bytes());
        data[48..56].copy_from_slice(&self.latest_sequence.to_le_bytes());
        data[56..64].copy_from_slice(&self.latest_id);
    }
}

struct Manifest {
    metadata: BackupMetadata,
    finalized: bool,
    bitmap: u64,
    sequence: u64,
    previous_id: [u8; 8],
}

impl Manifest {
    fn read(data: &[u8], wallet: &Pubkey) -> Result<Self, ProgramError> {
        if data.len() != MANIFEST_BYTES
            || &data[..8] != MANIFEST_MAGIC
            || &data[8..40] != wallet.as_ref()
        {
            return Err(ProgramError::InvalidAccountData);
        }
        let manifest = Self {
            metadata: BackupMetadata {
                id: bytes_at(data, 40),
                size: u32::from_le_bytes(bytes_at(data, 48)) as usize,
                digest: bytes_at(data, 52),
                codec: data[84],
            },
            finalized: data[85] == 1,
            bitmap: u64::from_le_bytes(bytes_at(data, 86)),
            sequence: u64::from_le_bytes(bytes_at(data, 94)),
            previous_id: bytes_at(data, 102),
        };
        if !manifest.metadata.valid()
            || data[85] > 1
            || data[110..] != [0, 0]
            || manifest.sequence == 0
            || manifest.bitmap & !manifest.metadata.complete_bitmap() != 0
            || (manifest.finalized && manifest.bitmap != manifest.metadata.complete_bitmap())
            || (!manifest.finalized && manifest.previous_id != NO_BACKUP)
            || manifest.previous_id == manifest.metadata.id
        {
            return Err(ProgramError::InvalidAccountData);
        }
        Ok(manifest)
    }

    fn write(&self, data: &mut [u8], wallet: &Pubkey) {
        data[..8].copy_from_slice(MANIFEST_MAGIC);
        data[8..40].copy_from_slice(wallet.as_ref());
        data[40..48].copy_from_slice(&self.metadata.id);
        data[48..52].copy_from_slice(&(self.metadata.size as u32).to_le_bytes());
        data[52..84].copy_from_slice(&self.metadata.digest);
        data[84] = self.metadata.codec;
        data[85] = u8::from(self.finalized);
        data[86..94].copy_from_slice(&self.bitmap.to_le_bytes());
        data[94..102].copy_from_slice(&self.sequence.to_le_bytes());
        data[102..110].copy_from_slice(&self.previous_id);
        data[110..].fill(0);
    }
}

fn bytes_at<const N: usize>(data: &[u8], offset: usize) -> [u8; N] {
    let mut bytes = [0; N];
    bytes.copy_from_slice(&data[offset..offset + N]);
    bytes
}

fn require_wallet(wallet: &AccountInfo) -> ProgramResult {
    if !wallet.is_signer {
        return Err(ProgramError::MissingRequiredSignature);
    }
    require_writable(wallet)
}

fn require_writable(account: &AccountInfo) -> ProgramResult {
    if !account.is_writable || account.executable {
        return Err(ProgramError::InvalidArgument);
    }
    Ok(())
}

fn require_system_program(system: &AccountInfo) -> ProgramResult {
    if !system_program::check_id(system.key) || !system.executable {
        return Err(ProgramError::IncorrectProgramId);
    }
    Ok(())
}

fn require_owned(account: &AccountInfo, program_id: &Pubkey, size: usize) -> ProgramResult {
    if account.owner != program_id || account.executable {
        return Err(ProgramError::IncorrectProgramId);
    }
    if account.data_len() != size {
        return Err(ProgramError::InvalidAccountData);
    }
    Ok(())
}

fn pda_bump(
    account: &AccountInfo,
    seeds: &[&[u8]],
    program_id: &Pubkey,
) -> Result<u8, ProgramError> {
    let (expected, bump) =
        Pubkey::try_find_program_address(seeds, program_id).ok_or(ProgramError::InvalidSeeds)?;
    if account.key != &expected {
        return Err(ProgramError::InvalidSeeds);
    }
    Ok(bump)
}

fn create_pda<'a>(
    wallet: &AccountInfo<'a>,
    account: &AccountInfo<'a>,
    system: &AccountInfo<'a>,
    program_id: &Pubkey,
    signer: &[&[u8]],
    size: usize,
) -> ProgramResult {
    if !system_program::check_id(account.owner) || account.executable || !account.data_is_empty() {
        return Err(ProgramError::InvalidAccountData);
    }
    let balance = account.try_lamports()?;
    let rent = Rent::get()?.minimum_balance(size);
    if balance == 0 {
        invoke_signed(
            &system_instruction::create_account(
                wallet.key,
                account.key,
                rent,
                size as u64,
                program_id,
            ),
            &[wallet.clone(), account.clone(), system.clone()],
            &[signer],
        )?;
    } else {
        // An empty PDA can already have lamports. Allocate and assign it without taking that balance.
        if balance < rent {
            invoke_signed(
                &system_instruction::transfer(wallet.key, account.key, rent - balance),
                &[wallet.clone(), account.clone(), system.clone()],
                &[],
            )?;
        }
        let accounts = [account.clone(), system.clone()];
        invoke_signed(
            &system_instruction::allocate(account.key, size as u64),
            &accounts,
            &[signer],
        )?;
        invoke_signed(
            &system_instruction::assign(account.key, program_id),
            &accounts,
            &[signer],
        )?;
    }
    require_owned(account, program_id, size)
}

/// Entry point for initialize, write a chunk, finalize, and cancel a pending upload.
pub fn process_instruction(
    program_id: &Pubkey,
    accounts: &[AccountInfo],
    instruction: &[u8],
) -> ProgramResult {
    match instruction.split_first() {
        Some((&0, fields)) if fields.len() == 45 => {
            let metadata = BackupMetadata {
                id: bytes_at(fields, 0),
                size: u32::from_le_bytes(bytes_at(fields, 8)) as usize,
                digest: bytes_at(fields, 12),
                codec: fields[44],
            };
            if !metadata.valid() {
                return Err(ProgramError::InvalidInstructionData);
            }
            initialize(program_id, accounts, metadata)
        }
        Some((&1, [chunk, fragment @ ..])) => {
            write_chunk(program_id, accounts, usize::from(*chunk), fragment)
        }
        Some((&2, [])) => finalize(program_id, accounts),
        Some((&3, fields)) if fields.len() == 16 => cancel_pending(
            program_id,
            accounts,
            u64::from_le_bytes(bytes_at(fields, 0)),
            u64::from_le_bytes(bytes_at(fields, 8)),
        ),
        _ => Err(ProgramError::InvalidInstructionData),
    }
}

fn initialize(
    program_id: &Pubkey,
    accounts: &[AccountInfo],
    metadata: BackupMetadata,
) -> ProgramResult {
    let [wallet, index_account, manifest_account, system] = accounts else {
        return Err(ProgramError::InvalidArgument);
    };
    require_wallet(wallet)?;
    require_writable(index_account)?;
    require_writable(manifest_account)?;
    require_system_program(system)?;
    let index_seed = [INDEX_SEED, wallet.key.as_ref()];
    let manifest_seed = [MANIFEST_SEED, wallet.key.as_ref(), metadata.id.as_slice()];
    let index_bump = [pda_bump(index_account, &index_seed, program_id)?];
    let manifest_bump = [pda_bump(manifest_account, &manifest_seed, program_id)?];

    let new_index = index_account.owner != program_id;
    let mut index = if new_index {
        WalletIndex::new()
    } else {
        require_owned(index_account, program_id, INDEX_BYTES)?;
        WalletIndex::read(&index_account.try_borrow_data()?, wallet.key)?
    };
    if manifest_account.owner == program_id {
        require_owned(manifest_account, program_id, MANIFEST_BYTES)?;
        let manifest = Manifest::read(&manifest_account.try_borrow_data()?, wallet.key)?;
        if manifest.metadata != metadata {
            return Err(BackupError::InitConflict.into());
        }
        if manifest.sequence >= index.next_sequence {
            return Err(ProgramError::InvalidAccountData);
        }
        return Ok(());
    }

    let sequence = index.next_sequence;
    index.next_sequence = sequence
        .checked_add(1)
        .ok_or(ProgramError::ArithmeticOverflow)?;
    if new_index {
        create_pda(
            wallet,
            index_account,
            system,
            program_id,
            &[INDEX_SEED, wallet.key.as_ref(), &index_bump],
            INDEX_BYTES,
        )?;
    }
    create_pda(
        wallet,
        manifest_account,
        system,
        program_id,
        &[
            MANIFEST_SEED,
            wallet.key.as_ref(),
            &metadata.id,
            &manifest_bump,
        ],
        MANIFEST_BYTES,
    )?;
    let manifest = Manifest {
        metadata,
        finalized: false,
        bitmap: 0,
        sequence,
        previous_id: NO_BACKUP,
    };
    manifest.write(&mut manifest_account.try_borrow_mut_data()?, wallet.key);
    index.write(&mut index_account.try_borrow_mut_data()?, wallet.key);
    Ok(())
}

fn write_chunk(
    program_id: &Pubkey,
    accounts: &[AccountInfo],
    chunk: usize,
    fragment: &[u8],
) -> ProgramResult {
    let [wallet, manifest_account, shard, system] = accounts else {
        return Err(ProgramError::InvalidArgument);
    };
    require_wallet(wallet)?;
    require_writable(manifest_account)?;
    require_writable(shard)?;
    require_system_program(system)?;
    require_owned(manifest_account, program_id, MANIFEST_BYTES)?;
    let mut manifest = Manifest::read(&manifest_account.try_borrow_data()?, wallet.key)?;
    pda_bump(
        manifest_account,
        &[MANIFEST_SEED, wallet.key.as_ref(), &manifest.metadata.id],
        program_id,
    )?;
    if chunk >= manifest.metadata.chunk_count()
        || fragment.len() != (manifest.metadata.size - chunk * CHUNK_BYTES).min(CHUNK_BYTES)
    {
        return Err(ProgramError::InvalidInstructionData);
    }
    let shard_number = [(chunk / CHUNKS_PER_SHARD) as u8];
    let shard_seed = [SHARD_SEED, manifest_account.key.as_ref(), &shard_number];
    let shard_bump = [pda_bump(shard, &shard_seed, program_id)?];
    let offset = chunk % CHUNKS_PER_SHARD * CHUNK_BYTES;
    let span = offset..offset + fragment.len();
    let bit = 1u64 << chunk;

    if manifest.bitmap & bit != 0 {
        require_owned(shard, program_id, SHARD_BYTES)?;
        if &shard.try_borrow_data()?[span] != fragment {
            return Err(BackupError::ChunkConflict.into());
        }
        return Ok(());
    }
    if shard.owner != program_id {
        create_pda(
            wallet,
            shard,
            system,
            program_id,
            &[
                SHARD_SEED,
                manifest_account.key.as_ref(),
                &shard_number,
                &shard_bump,
            ],
            SHARD_BYTES,
        )?;
    } else {
        require_owned(shard, program_id, SHARD_BYTES)?;
    }
    shard.try_borrow_mut_data()?[span].copy_from_slice(fragment);
    manifest.bitmap |= bit;
    manifest.write(&mut manifest_account.try_borrow_mut_data()?, wallet.key);
    Ok(())
}

fn finalize(program_id: &Pubkey, accounts: &[AccountInfo]) -> ProgramResult {
    let [wallet, index_account, manifest_account, shards @ ..] = accounts else {
        return Err(ProgramError::InvalidArgument);
    };
    require_wallet(wallet)?;
    require_writable(index_account)?;
    require_writable(manifest_account)?;
    require_owned(index_account, program_id, INDEX_BYTES)?;
    require_owned(manifest_account, program_id, MANIFEST_BYTES)?;
    pda_bump(
        index_account,
        &[INDEX_SEED, wallet.key.as_ref()],
        program_id,
    )?;
    let mut index = WalletIndex::read(&index_account.try_borrow_data()?, wallet.key)?;
    let mut manifest = Manifest::read(&manifest_account.try_borrow_data()?, wallet.key)?;
    pda_bump(
        manifest_account,
        &[MANIFEST_SEED, wallet.key.as_ref(), &manifest.metadata.id],
        program_id,
    )?;
    if manifest.bitmap != manifest.metadata.complete_bitmap() {
        return Err(BackupError::Incomplete.into());
    }
    if manifest.sequence >= index.next_sequence {
        return Err(ProgramError::InvalidAccountData);
    }
    if shards.len() != manifest.metadata.size.div_ceil(SHARD_BYTES) {
        return Err(ProgramError::InvalidArgument);
    }
    let mut data = Vec::with_capacity(shards.len());
    for (number, shard) in shards.iter().enumerate() {
        pda_bump(
            shard,
            &[SHARD_SEED, manifest_account.key.as_ref(), &[number as u8]],
            program_id,
        )?;
        require_owned(shard, program_id, SHARD_BYTES)?;
        data.push(shard.try_borrow_data()?);
    }
    if manifest.finalized {
        return Ok(());
    }
    if manifest.sequence <= index.latest_sequence {
        return Err(BackupError::StaleSequence.into());
    }
    let occupied: Vec<&[u8]> = data
        .iter()
        .enumerate()
        .map(|(number, shard)| {
            let remaining = manifest.metadata.size - number * SHARD_BYTES;
            &shard[..remaining.min(SHARD_BYTES)]
        })
        .collect();
    if hashv(&occupied).to_bytes() != manifest.metadata.digest {
        return Err(BackupError::DigestMismatch.into());
    }
    manifest.finalized = true;
    manifest.previous_id = index.latest_id;
    index.latest_id = manifest.metadata.id;
    index.latest_sequence = manifest.sequence;
    manifest.write(&mut manifest_account.try_borrow_mut_data()?, wallet.key);
    index.write(&mut index_account.try_borrow_mut_data()?, wallet.key);
    Ok(())
}

fn cancel_pending(
    program_id: &Pubkey,
    accounts: &[AccountInfo],
    sequence: u64,
    bitmap: u64,
) -> ProgramResult {
    let [wallet, index_account, manifest_account, shards @ ..] = accounts else {
        return Err(ProgramError::InvalidArgument);
    };
    require_wallet(wallet)?;
    require_owned(index_account, program_id, INDEX_BYTES)?;
    pda_bump(
        index_account,
        &[INDEX_SEED, wallet.key.as_ref()],
        program_id,
    )?;
    let index = WalletIndex::read(&index_account.try_borrow_data()?, wallet.key)?;

    require_writable(manifest_account)?;
    require_owned(manifest_account, program_id, MANIFEST_BYTES)?;
    let manifest = Manifest::read(&manifest_account.try_borrow_data()?, wallet.key)?;
    pda_bump(
        manifest_account,
        &[MANIFEST_SEED, wallet.key.as_ref(), &manifest.metadata.id],
        program_id,
    )?;
    if manifest.finalized {
        return Err(BackupError::AlreadyFinalized.into());
    }
    if manifest.sequence != sequence || manifest.bitmap != bitmap || sequence >= index.next_sequence
    {
        return Err(BackupError::PendingChanged.into());
    }

    // An occupied bitmap group is the only way a shard can have been allocated.
    let mask = (1 << CHUNKS_PER_SHARD) - 1;
    let allocated = (0..manifest.metadata.size.div_ceil(SHARD_BYTES))
        .filter(|number| bitmap & (mask << (number * CHUNKS_PER_SHARD)) != 0)
        .collect::<Vec<_>>();
    if shards.len() != allocated.len() {
        return Err(ProgramError::InvalidArgument);
    }
    for (shard, number) in shards.iter().zip(allocated) {
        require_writable(shard)?;
        require_owned(shard, program_id, SHARD_BYTES)?;
        pda_bump(
            shard,
            &[SHARD_SEED, manifest_account.key.as_ref(), &[number as u8]],
            program_id,
        )?;
    }
    // Keep the wallet index and its sequence/history. Refund only this upload's accounts.
    let closing = std::iter::once(manifest_account).chain(shards);
    let balance = closing
        .clone()
        .try_fold(wallet.try_lamports()?, |total, account| {
            total
                .checked_add(account.try_lamports()?)
                .ok_or(ProgramError::ArithmeticOverflow)
        })?;
    for account in closing {
        account.resize(0)?;
        account.assign(&system_program::id());
        **account.try_borrow_mut_lamports()? = 0;
    }
    **wallet.try_borrow_mut_lamports()? = balance;
    Ok(())
}
