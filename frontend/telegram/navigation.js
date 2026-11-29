import {importShared} from './__federation_fn_import-E6wRZccp.js';
import Telegram from './telegram-panel.js';
const {h, ref, cloneVNode} = await importShared('vue');

// Extend the baseline's existing navigation without changing compiled assets.
// Calling its setup in this component preserves its form state and host events.
export function withTelegram(Base, name) {
  return {
    ...Base, name, __name:name,
    setup(props, context) {
      const active=ref(false), visited=ref(false);
      const render=Base.setup(props,context);
      return (...args)=>{
        const original=render(...args);
        const children=original.children;
        const index=children.findIndex(node=>['配置板块','功能板块'].includes(node?.props?.['aria-label']));
        if(index<0) return original;
        const nav=children[index], slots=nav.children;
        const onSelect=nav.props['onUpdate:modelValue'];
        const nextNav=cloneVNode(nav,{
          modelValue:active.value?'telegram':nav.props.modelValue,
          class:'p115-tg-navigation',grow:true,
        });
        // Replace the handler: cloneVNode merges event listeners by default.
        nextNav.props['onUpdate:modelValue']=value=>{
          active.value=value==='telegram';
          if(active.value) visited.value=true;
          else if(Array.isArray(onSelect)) onSelect.forEach(fn=>fn(value));
          else onSelect?.(value);
        };
        nextNav.children={...slots,default:()=>{
          const tabs=slots.default();
          return [...tabs,h(tabs[0].type,{value:'telegram',key:'telegram'},{default:()=> 'Telegram'})];
        }};
        const result=cloneVNode(original);
        result.dynamicChildren=null;
        result.patchFlag=0;
        result.children=children.flatMap((node,i)=>{
          if(i===index) return [nextNav];
          if(!active.value) return [node];
          if(i===0) {
            const header=cloneVNode(node);
            header.dynamicChildren=null;header.patchFlag=0;
            header.children=[h('div',{class:'p115-brand'},[
              h('div',{class:'p115-brand-badge','aria-hidden':'true'},[
                h('svg',{viewBox:'0 0 24 24',width:20,height:20,fill:'none',stroke:'currentColor','stroke-width':1.9,'stroke-linecap':'round','stroke-linejoin':'round'},[
                  h('path',{d:'M21 3L3 10.5l7.2 2.4L12.6 20 21 3z'}),
                  h('path',{d:'M10.2 12.9L21 3'}),
                ]),
              ]),
              h('div',{class:'p115-grow'},[
                h('h2','Telegram 订阅'),
                h('div',{class:'p115-brand-sub'},'频道监控 · 115 分享自动导入 · 画质升级'),
              ]),
            ]),h('button',{type:'button',class:'p115-tg-button',onClick:()=>context.emit('close')},'关闭')];
            return [header];
          }
          return [];
        });
        if(visited.value) result.children.push(h('div',{
          key:'telegram-content',hidden:!active.value,class:'p115-tg-outlet',
        },[h(Telegram,{api:props.api,active:active.value})]));
        return result;
      };
    },
  };
}
