import json,shutil,subprocess,tempfile,unittest
from pathlib import Path
from gpumanager.probe import SOURCE_META_FILE, annotate_local_duplicates, weight_metadata


class WeightTests(unittest.TestCase):
    def test_config_names_and_missing(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)/'model';root.mkdir();config=root/'config.json'
            self.assertEqual(weight_metadata(root)['name'],'权重疑似缺失')
            config.write_text(json.dumps({'_name_or_path':'org/Model-7B','model_name':'fallback'}))
            self.assertEqual(weight_metadata(root)['name'],'Model-7B')
            config.write_text(json.dumps({'model_name':'Friendly model'}))
            self.assertEqual(weight_metadata(root)['name'],'Friendly model')
            config.write_text('{}')
            self.assertEqual(weight_metadata(root)['name'],'model')
            config.write_text('{broken')
            self.assertEqual(weight_metadata(root)['config_status'],'unreadable')
            config.write_bytes(b'x'*(1024*1024+1))
            self.assertEqual(weight_metadata(root)['config_status'],'unreadable')

    def test_hub_links_missing_shards_and_local_duplicates(self):
        with tempfile.TemporaryDirectory() as temp:
            base=Path(temp)

            # 1. ModelScope .mdl + README HF link + complete shard
            m1=base/'GLM-5.3-Flash'; m1.mkdir()
            (m1/'config.json').write_text(json.dumps({'model_type':'glm5_next','hidden_size':4096,'num_hidden_layers':40}))
            (m1/'.mdl').write_bytes(b'\x80\x04\x95#\x00\x00\x00\x00\x00\x00\x00}\x94\x8c\x02id\x94\x8c\x17ZhipuAI/GLM-5___3-Flash\x94s.')
            (m1/'model.safetensors').write_bytes(b'weights-data-1234')
            meta1=weight_metadata(m1)
            self.assertFalse(meta1['suspected_missing'])
            self.assertEqual(meta1['repo_id'],'ZhipuAI/GLM-5.3-Flash')
            self.assertEqual(meta1['hub_links'][0]['url'],'https://www.modelscope.cn/models/ZhipuAI/GLM-5.3-Flash')

            # 2. README with sibling models only attaches exact model match; missing shards auto-flagged
            m2=base/'CodeLlama-34b-Instruct-hf'; m2.mkdir()
            (m2/'config.json').write_text(json.dumps({'model_type':'llama'}))
            (m2/'README.md').write_text(
                'See https://huggingface.co/codellama/CodeLlama-7b-hf and '
                'https://huggingface.co/codellama/CodeLlama-34b-Instruct-hf/blob/main/LICENSE'
            )
            (m2/'model.safetensors.index.json').write_text(json.dumps({'weight_map':{'w':'model-00001-of-00002.safetensors'}}))
            (m2/'.msc').write_bytes(b'marker')
            meta2=weight_metadata(m2)
            self.assertTrue(meta2['suspected_missing'])
            self.assertEqual(meta2['weight_files_status'],'missing_shards')
            self.assertIn('缺少 1/1',meta2['missing_reason'])
            self.assertEqual(meta2['repo_id'],'codellama/CodeLlama-34b-Instruct-hf')
            urls={l['source']:l['url'] for l in meta2['hub_links']}
            self.assertEqual(urls['huggingface'],'https://huggingface.co/codellama/CodeLlama-34b-Instruct-hf')
            self.assertEqual(urls['modelscope'],'https://www.modelscope.cn/models/codellama/CodeLlama-34b-Instruct-hf')

            # 3. Duplicate complete directory (renamed) + source metadata file
            m3=base/'GLM-5_3-Flash-copy'; m3.mkdir()
            (m3/'config.json').write_text(json.dumps({'num_hidden_layers':40,'hidden_size':4096,'model_type':'glm5_next'}))
            (m3/'model.safetensors').write_bytes(b'weights-data-1234')
            (m3/SOURCE_META_FILE).write_text(json.dumps({'source':'huggingface','repo_id':'ZhipuAI/GLM-5.3-Flash'}))
            meta3=weight_metadata(m3)
            self.assertEqual(meta3['hub_links'][0]['url'],'https://huggingface.co/ZhipuAI/GLM-5.3-Flash')

            # 4. Same architecture & shard size but different weights (e.g. Base vs Instruct) must NOT collide
            m4=base/'GLM-5.3-Flash-Base'; m4.mkdir()
            (m4/'config.json').write_text(json.dumps({'model_type':'glm5_next','hidden_size':4096,'num_hidden_layers':40}))
            (m4/'model.safetensors').write_bytes(b'BASE-DIFF-1234567')
            meta4=weight_metadata(m4)

            rows=[{'path':str(m1),**meta1},{'path':str(m2),**meta2},{'path':str(m3),**meta3},{'path':str(m4),**meta4}]
            annotate_local_duplicates(rows)
            self.assertEqual(len(rows[0]['duplicates']),1)
            self.assertEqual(rows[0]['duplicates'][0]['path'],str(m3))
            self.assertEqual(rows[1]['duplicates'],[])
            self.assertEqual(rows[3]['duplicates'],[])

    def test_weights_ui_auto_collapse_and_download_panel(self):
        if not shutil.which('node'):
            self.skipTest('Node required for weights UI test')
        result=subprocess.run(['node','tests/test_weights_ui.cjs'],cwd=Path(__file__).resolve().parents[1],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
