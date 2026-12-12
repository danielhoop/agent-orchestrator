"""Check the chat view and stop controls using the actual browser JavaScript."""
import shutil
import subprocess
import unittest
from pathlib import Path


HTML = (Path(__file__).resolve().parents[1] / 'chat_web.html').read_text(encoding='utf-8')


@unittest.skipUnless(shutil.which('node'), 'Node.js is needed for the JavaScript UI checks')
class ChatViewControlsTests(unittest.TestCase):
    def run_js(self, source):
        result = subprocess.run(['node', '-e', source], text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_views_keep_user_guidance_with_workflow(self):
        code = HTML[HTML.index('function visibleChatMessages('):HTML.index('function render(state)')]
        self.run_js(code + r'''
const messages = [
  {role:'user',text:'hello'}, {role:'communicator',text:'reply'},
  {role:'user',text:'/message @worker Please continue'},
  {role:'user',channel:'workflow',text:'To worker: Forwarded guidance'},
  {role:'worker',text:'working'}, {role:'system',text:'status'}
];
function expect(mode, indexes) {
  const actual = visibleChatMessages(messages, mode);
  if (JSON.stringify(actual) !== JSON.stringify(indexes.map(i => messages[i]))) throw Error(mode);
}
expect('mixed', [0,1,2,3,4,5]);
expect('conversation', [0,1]);
expect('workflow', [2,3,4,5]);
''')

    def test_handoff_label_distinguishes_communicator_from_user(self):
        start = HTML.index('function chatMessageLabel(')
        end = HTML.index('function render(state)', start)
        self.run_js(HTML[start:end] + r"""
if (chatMessageLabel({role:'user', channel:'workflow'}) !== 'Communicator on your behalf') throw Error('handoff');
if (chatMessageLabel({role:'user', text:'/message @worker hi'}) !== 'You') throw Error('direct message');
if (chatMessageLabel({role:'communicator'}) !== 'Communicator') throw Error('communicator');
""")

    def test_funnel_menu_selects_each_view(self):
        start = HTML.index("const chatViewMenu = document.querySelector('#chat-view-menu');")
        end = HTML.index("const overview = document.querySelector('#overview')", start)
        code = HTML[start:end]
        self.run_js(r'''
const options = ['mixed','workflow','conversation'].map(value => ({
  dataset:{chatView:value}, attrs:{}, setAttribute(k,v){this.attrs[k]=v;},
  addEventListener(k,f){this.click=f;}
}));
const label = {textContent:''};
const summary = {attrs:{}, querySelector(){return label}, setAttribute(k,v){this.attrs[k]=v}, focus(){}};
const menu = {open:true, querySelector(){return summary}, querySelectorAll(){return options}, contains(){return false}};
const document = {querySelector(){return menu}, addEventListener(){}};
const storage = {}; const localStorage={getItem(k){return storage[k] || null}, setItem(k,v){storage[k]=v}};
let lastChatState = {}; let renders = 0; function render(){renders++}
''' + code + r'''
for (const [i, name] of ['All messages','Orchestrator messages','Communicator messages'].entries()) {
  menu.open=true; options[i].click();
  if (label.textContent!==name || menu.open || options[i].attrs['aria-pressed']!=='true') throw Error(name);
}
if (renders!==3 || storage['orchestrator-chat-view']!=='conversation') throw Error('selection not saved');
''')

    def test_stop_button_is_clickable_with_current_or_older_server(self):
        start = HTML.index('  busy = state.busy;', HTML.index('function render(state)'))
        end = HTML.index('\n}\nrecipient.addEventListener', start)
        code = 'function applyState(state) {\n' + HTML[start:end] + '\n}'
        self.run_js(r'''
let busy, sending=false, stoppingChat=false, stopError='';
const send={}, stopChat={}, stopRole={}, pauseRole={}, resumeChatQueue={}, status={};
const recipient={value:'communicator'}, independentRecipient={}, input={setAttribute(){}};
''' + code + r'''
for (const state of [{busy:true,chat_cancellable:true}, {busy:true}]) {
  applyState(state); if (stopChat.hidden || stopChat.disabled || !send.hidden) throw Error('Stop is unavailable');
}
applyState({busy:true,chat_cancellable:false}); if (stopChat.hidden || !stopChat.disabled || !send.hidden) throw Error('Finishing action is not cancellable');
applyState({busy:false}); if (!stopChat.hidden || send.hidden) throw Error('Send is unavailable');
stoppingChat=true; applyState({busy:true,chat_cancellable:true}); if (!stopChat.disabled) throw Error('duplicate stop allowed');
recipient.value='worker'; applyState({busy:true, workflow_cancellable_role:'worker'});
if (send.hidden || !stopChat.hidden || pauseRole.hidden || stopRole.hidden || stopRole.disabled) throw Error('worker controls');
recipient.value='coordinator'; applyState({busy:false,workflow_cancellable_role:'worker'});
if (stopRole.disabled || pauseRole.hidden || stopRole.title !== 'Interrupt worker') throw Error('active role controls');
applyState({busy:false,workflow_cancellable_role:null});
if (!stopRole.disabled) throw Error('stop should be disabled without an active role');
recipient.value='independent_reviewer'; applyState({independent_reviewer_enabled:false});
if (!independentRecipient.disabled || recipient.value !== 'communicator') throw Error('disabled reviewer');
''')

    def test_missing_stop_endpoint_explains_restart_and_reenables_button(self):
        start = HTML.index("stopChat.addEventListener('click'")
        end = HTML.index("document.querySelectorAll('[data-command]')", start)
        code = HTML[start:end]
        self.run_js(r'''
let stoppingChat=false, stopError=''; const status={textContent:''};
const stopChat={disabled:false,addEventListener(k,f){this.click=f}};
async function postSettings(){const e=new Error('Not found'); e.httpStatus=404; throw e}
async function refresh(){}
''' + code + r'''
(async () => { await stopChat.click();
  if (stopChat.disabled || !stopError.includes('Restart the orchestrator') || status.textContent!==stopError)
    throw Error('Missing endpoint did not offer recovery');
})().catch(error => { console.error(error); process.exitCode=1; });
''')

    def test_slash_commands_bypass_selected_recipient(self):
        start = HTML.index("form.addEventListener('submit'")
        end = HTML.index("resumeChatQueue.addEventListener", start)
        self.run_js(r'''
const form={addEventListener(event, handler){this.submit=handler}};
const input={value:''}, recipient={value:'worker'}, send={}; let snippet=null, sent=[];
function isCommand(text){return text.trimStart().startsWith('/')}
async function sendText(text){sent.push(text); return true}
''' + HTML[start:end] + r'''
(async () => {
  for (const value of ['/resume', '/delete cd038dec', 'Please continue']) {
    input.value=value; await form.submit({preventDefault(){}});
  }
  const expected=['/resume', '/delete cd038dec', '/message @worker Please continue'];
  if (JSON.stringify(sent)!==JSON.stringify(expected)) throw Error(JSON.stringify(sent));
})().catch(error => { console.error(error); process.exitCode=1; });
''')

    def test_stop_targets_active_role_instead_of_recipient(self):
        start = HTML.index("stopRole.addEventListener('click'")
        end = HTML.index("stopChat.addEventListener('click'", start)
        self.run_js(r'''
const stopRole={addEventListener(event, handler){this.click=handler}};
let lastChatState={workflow_cancellable_role:'worker'};
const recipient={value:'working_reviewer'}, status={}; let posted;
async function postSettings(path, body){posted={path,body}}
async function refresh(){} function render(){}
''' + HTML[start:end] + r'''
(async () => { await stopRole.click();
  if (posted.path!=='/api/stop-role' || posted.body.role!=='worker') throw Error(JSON.stringify(posted));
})().catch(error => { console.error(error); process.exitCode=1; });
''')


if __name__ == '__main__':
    unittest.main()
