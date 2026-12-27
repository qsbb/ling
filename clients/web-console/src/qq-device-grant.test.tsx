// @vitest-environment jsdom
import {cleanup,render,screen,fireEvent,waitFor} from '@testing-library/react';
import {afterEach,describe,it,expect,vi} from 'vitest';
import {api} from './api';
import {QQDeviceGrantPanel} from './components/QQDeviceGrantPanel';

afterEach(()=>{cleanup();vi.restoreAllMocks();});

describe('owner device grant & read-only reconciliation',()=>{
 it('pins receiver and subject to a bound private window and never sends another apply',async()=>{
  vi.spyOn(api,'qqDevice').mockResolvedValue({grant:null,available:[]});
  const save=vi.spyOn(api,'saveQQDevice').mockResolvedValue({granted:true});
  const check=vi.spyOn(api,'reconcileQQDevice').mockResolvedValue({state:'observation_requested',can_submit:false});
  const win={id:'w',title:'本人窗口',subject_id:'s',instance_id:'main',receiver:'800001',channel:'onebot',visibility:'subject_private',bound:true,grant_revision:1};
  const {container}=render(<QQDeviceGrantPanel windows={[win]} operation={{id:'o',state:'unknown',digest:'d',summary:'',tool_id:'qq_membership_apply',window_id:'w'}} onRefresh={()=>{}}/>);
  fireEvent.click(screen.getByText('授权 QQ 客户端设备或只读核对申请'));
  await waitFor(()=>expect(api.qqDevice).toHaveBeenCalled());
  fireEvent.change(screen.getByLabelText('设备要操作的原账号/窗口'),{target:{value:'w'}});
  fireEvent.click(screen.getByLabelText('按群号提出申请'));
  fireEvent.change(screen.getByLabelText('确切目标（每行一个 QQ 号、群号或设置键）'),{target:{value:'40001'}});
  fireEvent.click(screen.getByText('保存设备授权'));
  await waitFor(()=>expect(save).toHaveBeenCalledWith({window_id:'w',subject_id:'s',instance_id:'main',receiver:'800001',actions:['qq.membership.apply'],targets:['40001']}));
  fireEvent.change(screen.getByLabelText('原申请群号'),{target:{value:'40001'}});
  await waitFor(()=>expect(container.querySelector<HTMLButtonElement>('button[disabled]')?.textContent).not.toContain('只读核对原申请'));
  fireEvent.click(screen.getByText('只读核对原申请（不重新提交）'));
  await waitFor(()=>expect(check).toHaveBeenCalledWith('o','40001'));
 });
 it('grants Android only for an explicitly bound host and exact read-only names, not an add request',async()=>{
  vi.spyOn(api,'qqDevice').mockResolvedValue({grant:null,available:[]});
  const save=vi.spyOn(api,'saveQQDevice').mockResolvedValue({granted:true});
  const win={id:'w',title:'合成私窗',subject_id:'s',instance_id:'main',receiver:'800001',channel:'onebot',visibility:'subject_private',bound:true,grant_revision:0};
  render(<QQDeviceGrantPanel windows={[win]} operation={null} onRefresh={()=>{}}/>);
  fireEvent.click(screen.getByText('授权 QQ 客户端设备或只读核对申请'));
  await waitFor(()=>expect(api.qqDevice).toHaveBeenCalled());
  fireEvent.change(screen.getByLabelText('设备要操作的原账号/窗口'),{target:{value:'w'}});
  fireEvent.change(screen.getByLabelText('授权的设备驱动'),{target:{value:'android_uiautomator2'}});
  fireEvent.click(screen.getByLabelText('按名称查群（只读）'));
  fireEvent.change(screen.getByLabelText(/可查询的精确名称/),{target:{value:'合成测试组 A'}});
  const button=screen.getByText('保存设备授权') as HTMLButtonElement;
  expect(button.disabled).toBe(true);
  fireEvent.change(screen.getByLabelText(/已核准设备与 QQ 版本控件合同/),{target:{value:'a'.repeat(64)}});
  expect(button.disabled).toBe(false);
  fireEvent.click(button);
  await waitFor(()=>expect(save).toHaveBeenCalledWith({
    window_id:'w',subject_id:'s',instance_id:'main',receiver:'800001',client_kind:'android_uiautomator2',
    host_binding:'a'.repeat(64),actions:['qq.client.find_groups_by_name'],targets:[],search_names:['合成测试组 A'],
  }));
 });
});

it('小程序授权只保存全名，切换设备或私窗时清空原名单',async()=>{
  vi.spyOn(api,'qqDevice').mockResolvedValue({grant:null,available:[]});
  const save=vi.spyOn(api,'saveQQDevice').mockResolvedValue({granted:true});
  const win={id:'w',title:'示例私窗',subject_id:'s',instance_id:'main',receiver:'800001',channel:'onebot',visibility:'subject_private',bound:true,grant_revision:0};
  render(<QQDeviceGrantPanel windows={[win,{...win,id:'w2',receiver:'800002'}]} operation={null} onRefresh={()=>{}}/>);
  fireEvent.click(screen.getByText('授权 QQ 客户端设备或只读核对申请'));
  await waitFor(()=>expect(api.qqDevice).toHaveBeenCalled());
  const choose=(id:string)=>fireEvent.change(screen.getByLabelText('设备要操作的原账号/窗口'),{target:{value:id}});
  const toggle=()=>fireEvent.click(screen.getByLabelText('打开指定小程序'));
  const edit=()=>screen.getByLabelText(/允许打开的小程序全名/) as HTMLTextAreaElement;
  const button=screen.getByText('保存设备授权') as HTMLButtonElement;
  choose('w');
  toggle();
  expect(button.disabled).toBe(true);
  expect(screen.queryByLabelText(/确切目标/)).toBeNull();
  fireEvent.change(edit(),{target:{value:'mqqapi://example'}});
  expect(button.disabled).toBe(true);
  expect(screen.getByRole('alert').textContent).toContain('去掉链接');
  fireEvent.change(edit(),{target:{value:'示例日历'}});
  choose('w2');
  toggle();
  expect(edit().value).toBe('');
  fireEvent.change(edit(),{target:{value:'示例日历\n 记事本 '}});
  fireEvent.click(button);
  await waitFor(()=>expect(save).toHaveBeenCalledWith({
    window_id:'w2',subject_id:'s',instance_id:'main',receiver:'800002',
    actions:['qq.client.open_miniapp'],targets:[],miniapp_names:['示例日历','记事本'],
  }));
});
