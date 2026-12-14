"""Exercise the task overview's actual JavaScript sorting and menu."""
import shutil
import subprocess
import unittest
from pathlib import Path


HTML = (Path(__file__).resolve().parents[1] / 'chat_web.html').read_text(encoding='utf-8')


@unittest.skipUnless(shutil.which('node'), 'Node.js is needed for the JavaScript UI checks')
class TaskSortTests(unittest.TestCase):
    def run_js(self, code):
        result = subprocess.run(['node', '-e', code], text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_dependency_order_and_reverse(self):
        start = HTML.index('function dependencyOrder(')
        end = HTML.index('function renderTaskList()', start)
        self.run_js(HTML[start:end] + r'''
const entries = [
  {id:'T004',sort_key:1,depends:['T02','t001']},
  {id:'T003',sort_key:3,depends:['T002']},
  {id:'T002',sort_key:2,depends:['t001']},
  {id:'T001',sort_key:4},
  {id:'T005',sort_key:5,depends:['T999']}
];
const ordered=dependencyOrder(entries), ids=ordered.map(task=>task.id);
if (ids.join(',')!=='T001,T002,T004,T003,T005') throw Error(ids);
const reverse=[...ordered].reverse().map(task=>task.id);
for (const [before,after] of [['T004','T002'],['T004','T001'],['T003','T002'],['T002','T001']])
  if (reverse.indexOf(before)>=reverse.indexOf(after)) throw Error(reverse);
const cyclic=[{id:'001',depends:['002']},{id:'002',depends:['001']},{id:'003'}];
if (dependencyOrder(cyclic).length!==3) throw Error('Cycle hides tasks');
''')

    def test_menu_lists_and_selects_all_modes(self):
        mode_start = HTML.index('const sortModes = ')
        mode_end = HTML.index('\nlet sortIndex', mode_start)
        menu_start = HTML.index('for (const [index, mode] of sortModes.entries())')
        menu_end = HTML.index("document.querySelector('#open-tasks')", menu_start)
        self.run_js(r'''
const label={}, taskSort={attrs:{},setAttribute(k,v){this.attrs[k]=v},focus(){}};
const taskSortMenu={open:true,contains(){return false},addEventListener(){}};
const taskSortOptions={children:[],append(button){this.children.push(button)}};
const taskList={parentElement:{addEventListener(){}}}, taskDialog={};
const document={querySelector(){return label},addEventListener(){}};
let sortIndex=0, rendered=0; function renderTaskList(){rendered++}
function taskButton(label, click){return {label,click,attrs:{},setAttribute(k,v){this.attrs[k]=v}}}
''' + HTML[mode_start:mode_end] + '\n' + HTML[menu_start:menu_end] + r'''
if (taskSortOptions.children.length!==6) throw Error('missing sort mode');
for (let i=0; i<taskSortOptions.children.length; i++) {
  taskSortMenu.open=true; taskSortOptions.children[i].click();
  if (sortIndex!==i || taskSortMenu.open || taskSortOptions.children[i].attrs['aria-pressed']!=='true') throw Error('selection '+i);
}
if (rendered!==6 || label.textContent!=='Dependencies ↓') throw Error('selection not rendered');
''')


if __name__ == '__main__':
    unittest.main()
