"""Bounded host observations. No commands supplied by HTTP clients are executed."""
import subprocess,os,csv,json,time,pathlib,signal,shutil,hashlib,re

SOURCE_META_FILE = '.gpu-manager-source.json'
WEIGHT_FILE_EXTS = ('.safetensors', '.bin', '.gguf', '.pt', '.pth', '.onnx', '.ckpt', '.msgpack', '.h5')
REPO_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}/[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
MDL_ID_RE = re.compile(rb'id.{0,12}?([A-Za-z0-9][A-Za-z0-9._-]{0,127}/[A-Za-z0-9][A-Za-z0-9._-]{0,127})')
HF_URL_RE = re.compile(r'https?://(?:www\.)?(?:huggingface\.co|hf-mirror\.com)/([A-Za-z0-9][A-Za-z0-9._-]*)/([A-Za-z0-9][A-Za-z0-9._-]*)', re.I)
MS_URL_RE = re.compile(r'https?://(?:www\.)?modelscope\.(?:cn|ai)/models/([A-Za-z0-9][A-Za-z0-9._-]*)/([A-Za-z0-9][A-Za-z0-9._-]*)', re.I)
HF_NON_MODEL_PREFIXES = frozenset({'datasets', 'spaces', 'docs', 'blog', 'papers', 'models', 'organizations', 'settings', 'join', 'login'})


def command(args,timeout=10):
    r=subprocess.run(args,capture_output=True,text=True,timeout=timeout)
    if r.returncode: raise RuntimeError(r.stderr[:600] or 'Command failed: '+args[0])
    return r.stdout


def proc_identity(pid):
    p=pathlib.Path('/proc')/str(pid)
    stat=(p/'stat').read_text().rsplit(')',1)[1].split()
    return {'pid':pid,'start_ticks':stat[19],'cwd':os.readlink(p/'cwd'),'uid':p.stat().st_uid,
            'name':(p/'comm').read_text().strip()}


def gpu_sample():
    rows=list(csv.reader(command(['nvidia-smi','--query-gpu=index,uuid,name,memory.total,memory.used,utilization.gpu,temperature.gpu,power.draw','--format=csv,noheader,nounits']).splitlines()))
    cards=[]
    for r in rows:
        cards.append(dict(index=int(r[0]),uuid=r[1].strip(),name=r[2].strip(),total_mb=float(r[3]),
                          used_mb=float(r[4]),util=float(r[5]),temperature=float(r[6]),power=float(r[7])))
    byuuid={g['uuid']:g['index'] for g in cards}
    processes=[]
    rows=csv.reader(command(['nvidia-smi','--query-compute-apps=pid,gpu_uuid,used_gpu_memory','--format=csv,noheader,nounits']).splitlines())
    for r in rows:
        if len(r)<2 or r[1].strip() not in byuuid: continue
        pid=int(r[0])
        try: p=proc_identity(pid)
        except OSError: continue # Exited before observation; never guess PID ownership.
        p.update(gpu=byuuid[r[1].strip()],memory_mb=float(r[2]) if r[2].strip().isdigit() else None)
        processes.append(p)
    return {'at':time.time(),'cards':cards,'processes':processes,'error':None}


def terminate(p):
    """pidfd binds the signal to this process, not a subsequently reused PID."""
    if p.get('internal'): return 'service_exempt'
    fd=os.pidfd_open(p['pid'])
    try:
        current=proc_identity(p['pid'])
        if current['start_ticks']!=p['start_ticks'] or current['cwd']!=p['cwd']:
            return 'changed_before_signal'
        signal.pidfd_send_signal(fd,signal.SIGKILL)
        return 'killed'
    finally: os.close(fd)


def sizes(root,timeout=120):
    if not os.path.isdir(root): return []
    text=command(['du','-x','-B1','--max-depth=1',root],timeout)
    result=[]
    for line in text.splitlines():
        size,path=line.split('\t',1)
        if path!=root: result.append({'path':path,'bytes':int(size)})
    return sorted(result,key=lambda r:-r['bytes'])


def normalize_model_key(text):
    if not isinstance(text, str): return ''
    s = text.strip().replace('___', '.')
    s = re.sub(r'\.from-weights$', '', s, flags=re.I)
    s = re.sub(r'\.git$', '', s, flags=re.I)
    return re.sub(r'[^a-z0-9]+', '-', s.lower()).strip('-')


def config_fingerprint(data):
    if not isinstance(data, dict):
        return {'canonical_sha256': '', 'arch_sig': {}, 'model_type': '', 'architectures': []}
    canonical = json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('utf-8')
    canonical_sha256 = hashlib.sha256(canonical).hexdigest()
    text_cfg = data.get('text_config') if isinstance(data.get('text_config'), dict) else {}
    def pick(key):
        val = data.get(key)
        return val if val is not None else text_cfg.get(key)
    qcfg = data.get('quantization_config') if isinstance(data.get('quantization_config'), dict) else {}
    quant_sig = {}
    for k in ('quant_method', 'bits', 'format', 'fmt', 'activation_scheme', 'weight_block_size'):
        if qcfg.get(k) is not None:
            quant_sig[k] = qcfg.get(k)
    archs = sorted(str(a) for a in (data.get('architectures') or []) if isinstance(a, str))
    model_type = str(data.get('model_type') or '')
    arch_sig = {
        'model_type': model_type,
        'architectures': archs,
        'hidden_size': pick('hidden_size'),
        'num_hidden_layers': pick('num_hidden_layers'),
        'vocab_size': pick('vocab_size'),
        'num_attention_heads': pick('num_attention_heads'),
        'intermediate_size': pick('intermediate_size'),
        'dtype': str(pick('torch_dtype') or pick('dtype') or ''),
        'quant': quant_sig,
    }
    return {
        'canonical_sha256': canonical_sha256,
        'arch_sig': arch_sig,
        'model_type': model_type,
        'architectures': archs,
    }


def _scan_weight_files(directory):
    """Inspect weight files and index completeness without hashing gigabytes."""
    has_active_dl = False
    weight_files = []  # [(rel_path, size)]
    try:
        entries = list(directory.iterdir())
    except OSError:
        return {'status': 'unreadable', 'files': [], 'index_total': 0, 'index_present': 0, 'index_sha256': '', 'missing_reason': ''}

    for item in entries:
        name = item.name
        if name.endswith(('.part', '.aria2', '.incomplete')):
            has_active_dl = True
        try:
            if item.is_file():
                low = name.lower()
                if any(low.endswith(ext) for ext in WEIGHT_FILE_EXTS):
                    sz = item.stat().st_size
                    if sz > 0:
                        weight_files.append((name, sz))
            elif item.is_dir() and not name.startswith('.'):
                # One-level check for diffusers / multimodal sub-components (unet, transformer, etc.)
                for sub in item.iterdir():
                    if sub.name.endswith(('.part', '.aria2', '.incomplete')):
                        has_active_dl = True
                    elif sub.is_file():
                        low = sub.name.lower()
                        if any(low.endswith(ext) for ext in WEIGHT_FILE_EXTS):
                            sz = sub.stat().st_size
                            if sz > 0:
                                weight_files.append((f'{name}/{sub.name}', sz))
        except OSError:
            continue

    weight_files.sort()
    index_total = 0
    index_present = 0
    index_sha256 = ''
    for idx_name in ('model.safetensors.index.json', 'pytorch_model.bin.index.json'):
        idx_path = directory / idx_name
        if not idx_path.is_file():
            continue
        try:
            raw = idx_path.read_bytes()
            if len(raw) > 16 * 1024 * 1024:
                continue
            idx_data = json.loads(raw)
            wmap = idx_data.get('weight_map') if isinstance(idx_data, dict) else None
            if isinstance(wmap, dict) and wmap:
                shards = sorted(set(str(v) for v in wmap.values() if isinstance(v, str)))
                index_total = len(shards)
                index_sha256 = hashlib.sha256(
                    json.dumps(shards, separators=(',', ':')).encode('utf-8')
                ).hexdigest()
                for shard in shards:
                    parts = pathlib.PurePosixPath(shard).parts
                    if not parts or '..' in parts or pathlib.PurePosixPath(shard).is_absolute():
                        continue
                    sp = directory.joinpath(*parts)
                    if sp.is_file() and sp.stat().st_size > 0:
                        index_present += 1
                break
        except (OSError, ValueError, UnicodeError):
            continue

    if has_active_dl:
        status, reason = 'downloading', '正在下载中'
    elif index_total > 0 and index_present < index_total:
        status, reason = 'missing_shards', f'缺少 {index_total - index_present}/{index_total} 个权重分片'
    elif not weight_files:
        status, reason = 'missing_weights', '未发现模型权重文件'
    else:
        status, reason = 'ok', ''

    return {
        'status': status,
        'files': weight_files,
        'index_total': index_total,
        'index_present': index_present,
        'index_sha256': index_sha256,
        'missing_reason': reason,
    }


def _extract_mdl_repo_id(directory):
    mdl = directory / '.mdl'
    if not mdl.is_file():
        return ''
    try:
        raw = mdl.read_bytes()[:65536]
    except OSError:
        return ''
    m = MDL_ID_RE.search(raw)
    if not m:
        return ''
    candidate = m.group(1).decode('ascii', errors='ignore').replace('___', '.')
    return candidate if REPO_ID_RE.fullmatch(candidate) else ''


def _extract_readme_hub_repos(directory, match_keys):
    readme = directory / 'README.md'
    if not readme.is_file():
        return '', ''
    try:
        text = readme.read_bytes()[:32768].decode('utf-8', errors='ignore')
    except OSError:
        return '', ''
    hf_match = ''
    ms_match = ''
    for org, model in HF_URL_RE.findall(text):
        if org.lower() in HF_NON_MODEL_PREFIXES:
            continue
        model_clean = re.sub(r'\.git$', '', model, flags=re.I)
        if normalize_model_key(model_clean) in match_keys:
            cand = f'{org}/{model_clean}'
            if REPO_ID_RE.fullmatch(cand):
                hf_match = cand
                break
    for org, model in MS_URL_RE.findall(text):
        model_clean = re.sub(r'\.git$', '', model, flags=re.I)
        if normalize_model_key(model_clean) in match_keys:
            cand = f'{org}/{model_clean}'
            if REPO_ID_RE.fullmatch(cand):
                ms_match = cand
                break
    return hf_match, ms_match


def _infer_hub_links(directory, config_data, display_name):
    links_by_source = {}
    primary_repo = ''

    # 1. Exact metadata saved by GPU Manager downloader
    src_meta = directory / SOURCE_META_FILE
    if src_meta.is_file():
        try:
            meta = json.loads(src_meta.read_bytes()[:65536].decode('utf-8'))
            if isinstance(meta, dict):
                src = str(meta.get('source') or '').lower()
                rid = str(meta.get('repo_id') or '').strip()
                url = str(meta.get('url') or '').strip()
                if src in ('huggingface', 'modelscope') and REPO_ID_RE.fullmatch(rid):
                    primary_repo = rid
                    if not url:
                        url = f'https://www.modelscope.cn/models/{rid}' if src == 'modelscope' else f'https://huggingface.co/{rid}'
                    links_by_source[src] = {
                        'source': src,
                        'label': 'MS' if src == 'modelscope' else 'HF',
                        'repo_id': rid,
                        'url': url,
                    }
        except (OSError, ValueError, UnicodeError):
            pass

    # 2. Local SDK markers
    mdl_repo = _extract_mdl_repo_id(directory)
    has_ms_marker = bool(mdl_repo) or (directory / '.msc').is_file() or (directory / '.mv').is_file()
    has_hf_marker = (directory / '.cache' / 'huggingface').is_dir() or (directory / '.huggingface').is_dir()

    if mdl_repo:
        primary_repo = primary_repo or mdl_repo
        links_by_source.setdefault('modelscope', {
            'source': 'modelscope',
            'label': 'MS',
            'repo_id': mdl_repo,
            'url': f'https://www.modelscope.cn/models/{mdl_repo}',
        })

    # 3. config.json _name_or_path / name_or_path
    cfg_repo = ''
    if isinstance(config_data, dict):
        for key in ('_name_or_path', 'name_or_path'):
            val = config_data.get(key)
            if isinstance(val, str):
                cleaned = val.strip().strip('/')
                if not val.strip().startswith(('/', '.')) and REPO_ID_RE.fullmatch(cleaned):
                    cfg_repo = cleaned
                    break

    # 4. README.md hub links whose model name matches this directory
    match_keys = {k for k in (normalize_model_key(directory.name), normalize_model_key(display_name)) if k}
    if cfg_repo:
        match_keys.add(normalize_model_key(cfg_repo.split('/', 1)[1]))
    hf_readme, ms_readme = _extract_readme_hub_repos(directory, match_keys)

    if hf_readme:
        primary_repo = primary_repo or hf_readme
        links_by_source.setdefault('huggingface', {
            'source': 'huggingface',
            'label': 'HF',
            'repo_id': hf_readme,
            'url': f'https://huggingface.co/{hf_readme}',
        })
    if ms_readme:
        primary_repo = primary_repo or ms_readme
        links_by_source.setdefault('modelscope', {
            'source': 'modelscope',
            'label': 'MS',
            'repo_id': ms_readme,
            'url': f'https://www.modelscope.cn/models/{ms_readme}',
        })

    inferred_repo = primary_repo or cfg_repo
    if has_ms_marker and inferred_repo and 'modelscope' not in links_by_source:
        links_by_source['modelscope'] = {
            'source': 'modelscope',
            'label': 'MS',
            'repo_id': inferred_repo,
            'url': f'https://www.modelscope.cn/models/{inferred_repo}',
        }
    if has_hf_marker and inferred_repo and 'huggingface' not in links_by_source:
        links_by_source['huggingface'] = {
            'source': 'huggingface',
            'label': 'HF',
            'repo_id': inferred_repo,
            'url': f'https://huggingface.co/{inferred_repo}',
        }
    if not links_by_source and cfg_repo:
        links_by_source['huggingface'] = {
            'source': 'huggingface',
            'label': 'HF',
            'repo_id': cfg_repo,
            'url': f'https://huggingface.co/{cfg_repo}',
        }
    if has_ms_marker and 'modelscope' not in links_by_source:
        links_by_source['modelscope'] = {'source': 'modelscope', 'label': 'MS', 'repo_id': '', 'url': ''}
    if has_hf_marker and 'huggingface' not in links_by_source:
        links_by_source['huggingface'] = {'source': 'huggingface', 'label': 'HF', 'repo_id': '', 'url': ''}

    ordered = [links_by_source[k] for k in ('modelscope', 'huggingface') if k in links_by_source]
    return inferred_repo, ordered


def weight_metadata(path):
    directory=pathlib.Path(path); config=directory/'config.json'
    result={'name':directory.name,'config_status':'ok'}
    config_data=None
    try:
        with config.open('rb') as stream:
            raw=stream.read(1024*1024+1)
        if len(raw)>1024*1024: raise ValueError('config too large')
        data=json.loads(raw)
        if not isinstance(data,dict): raise ValueError('config must be an object')
        config_data=data
        for key in ('_name_or_path','name_or_path','model_name','name'):
            value=data.get(key)
            if isinstance(value,str) and value.strip():
                result['name']=value.strip().rstrip('/').rsplit('/',1)[-1][:300]
                result['name_source']=key
                break
    except FileNotFoundError:
        result.update(name='权重疑似缺失',config_status='missing')
    except (OSError,ValueError,UnicodeError):
        result['config_status']='unreadable'

    fp = config_fingerprint(config_data) if config_data is not None else {'canonical_sha256': '', 'arch_sig': {}, 'model_type': '', 'architectures': []}
    scan = _scan_weight_files(directory)
    repo_id, hub_links = _infer_hub_links(directory, config_data, result['name'])

    suspected_missing = (
        result['config_status'] == 'missing'
        or scan['status'] in ('missing_shards', 'missing_weights')
    )
    missing_reason = '缺少 config.json' if result['config_status'] == 'missing' else scan['missing_reason']

    result.update({
        'repo_id': repo_id,
        'hub_links': hub_links,
        'model_type': fp['model_type'],
        'architectures': fp['architectures'],
        'config_sha256': fp['canonical_sha256'],
        'weight_files_status': scan['status'],
        'weight_file_count': len(scan['files']),
        'index_shards_total': scan['index_total'],
        'index_shards_present': scan['index_present'],
        'suspected_missing': suspected_missing,
        'missing_reason': missing_reason,
    })
    # Internal fingerprints for inventory-level duplicate annotation (stripped before returning).
    result['_file_sig'] = hashlib.sha256(
        json.dumps([(p.rsplit('/', 1)[-1], s) for p, s in scan['files']], separators=(',', ':')).encode('utf-8')
    ).hexdigest() if scan['files'] else ''
    sample_hash = ''
    if scan['files']:
        h = hashlib.sha256()
        sample_targets = [scan['files'][0]] + ([scan['files'][-1]] if len(scan['files']) > 1 else [])
        for rel_p, sz in sample_targets:
            fp_path = directory.joinpath(*rel_p.split('/'))
            try:
                with fp_path.open('rb') as sf:
                    h.update(sf.read(65536))
                    if sz > 65536:
                        sf.seek(max(0, sz - 65536))
                        h.update(sf.read(65536))
            except OSError:
                pass
        sample_hash = h.hexdigest()
    result['_sample_sig'] = sample_hash
    return result


def annotate_local_duplicates(rows):
    """Detect duplicate complete weight directories in /data/weights/ by files, sample bytes, config, and repo ID."""
    complete = [r for r in rows if not r.get('suspected_missing') and r.get('weight_file_count', 0) > 0]
    for r in rows:
        r['duplicates'] = []
    for i, a in enumerate(complete):
        for b in complete[i + 1:]:
            reasons = []
            same_files = bool(a.get('_file_sig') and a['_file_sig'] == b.get('_file_sig'))
            same_sample = bool(a.get('_sample_sig') and a['_sample_sig'] == b.get('_sample_sig'))
            if same_files and same_sample:
                reasons.append('权重文件与内容指纹一致')
            if a.get('repo_id') and b.get('repo_id') and a['repo_id'].lower() == b['repo_id'].lower():
                reasons.append(f"关联同一仓库 {a['repo_id']}")
            elif (a.get('config_sha256') and a['config_sha256'] == b.get('config_sha256')
                  and same_files and same_sample):
                reasons.append('config.json 与权重文件一致')
            if reasons:
                reason_text = '、'.join(reasons)
                a['duplicates'].append({'path': b['path'], 'name': b.get('name') or b['path'].rsplit('/', 1)[-1], 'reason': reason_text})
                b['duplicates'].append({'path': a['path'], 'name': a.get('name') or a['path'].rsplit('/', 1)[-1], 'reason': reason_text})
    for r in rows:
        r.pop('_file_sig', None)
        r.pop('_sample_sig', None)
    return rows


def weights_dir():
    return os.environ.get('GPU_MANAGER_WEIGHTS_DIR') or '/data/weights'


def _disk_usage_for(path):
    target=pathlib.Path(path)
    while not target.exists():
        parent=target.parent
        if parent==target: break
        target=parent
    total,used,free=shutil.disk_usage(target)
    return {'path':str(target),'total':total,'used':used,'free':free}


def inventory():
    wdir=weights_dir()
    data={'at':time.time(),'errors':{},'weights_dir':wdir}
    for key,root in [('root','/'),('home','/home'),('weights',wdir)]:
        try:
            data[key]=sizes(root)
            if key=='weights':
                for row in data[key]: row.update(weight_metadata(row['path']))
                annotate_local_duplicates(data[key])
        except Exception as e: data[key]=[]; data['errors'][key]=str(e)
    for key,cmd in [('images',['docker','image','ls','--no-trunc','--format','{{json .}}']),
                    ('containers',['docker','ps','-a','--no-trunc','--format','{{json .}}'])]:
        try:
            data[key]=[json.loads(x) for x in command(cmd,20).splitlines()]
            if key=='images': data[key].sort(key=lambda x:x.get('CreatedAt',''),reverse=True)
        except Exception as e: data[key]=[]; data['errors'][key]=str(e)
    try: data['mounts']=json.loads(command(['findmnt','--json','-o','TARGET,SOURCE,FSTYPE,SIZE,USED,AVAIL'],10))
    except Exception as e: data['errors']['mounts']=str(e)
    total,used,free=shutil.disk_usage('/')
    data['disk']={'total':total,'used':used,'free':free}
    try: data['weights_disk']=_disk_usage_for(wdir)
    except Exception as e: data['weights_disk']=data['disk']; data['errors']['weights_disk']=str(e)
    return data
