import {editProfileImage} from './profile-image-editor';
import {showToast} from './toasts';
import {artworkIdentity,responsiveArtwork} from './responsive-artwork';
import {PROFILE_BACKGROUND_ASPECT} from './profile-crop-geometry';
import {publishProfileImageChange} from './profile-image-sync';

export function mountGalleryArtworkActions(viewer:HTMLDialogElement,info:any,signal:AbortSignal,
  selected:()=>{url?:string;artworkId?:string;artwork:boolean},pinned:(url:string|null,artworkId?:string)=>void) {
  if(!info.bannerViewer)return ()=>{};
  const actions=document.createElement('div');actions.className='gallery-artwork-actions';
  const pin=document.createElement('button');pin.type='button';pin.className='gallery-primary-action';pin.textContent='Use for this game';
  const profile=document.createElement('button');profile.type='button';profile.textContent='Use as profile background';
  actions.append(pin,profile);viewer.append(actions);
  let saved:string|undefined,savedArtworkId:string|undefined;
  const isSaved=(current:ReturnType<typeof selected>)=>!!saved&&!!current.url&&(
    artworkIdentity(saved)===artworkIdentity(current.url)||!!savedArtworkId&&savedArtworkId===current.artworkId);
  const paint=()=>{
    const current=selected();actions.hidden=!current.artwork||!current.url;
    pin.hidden=info.type!=='game';pin.textContent=isSaved(current)?'Use automatic banner':'Use for this game';
  };
  pin.addEventListener('click',async()=>{
    const current=selected();if(!current.url||pin.disabled)return;
    pin.disabled=true;
    try{const image=isSaved(current)?null:current.url;
      const response=await fetch(`/api/proxy/tracking/games/works/${info.id}/banner`,{
        method:'PUT',signal,headers:{'Content-Type':'application/json'},body:JSON.stringify({image,
          artwork_id:image?current.artworkId:undefined})});
      if(!response.ok)throw new Error('Unable to save artwork. Please try again.');
      const {pinned_banner,pinned_banner_artwork_id}=await response.json() as {pinned_banner:string|null;pinned_banner_artwork_id?:string};
      saved=pinned_banner||undefined;savedArtworkId=pinned_banner_artwork_id;
      pinned(pinned_banner,pinned_banner_artwork_id);paint();
      showToast(pinned_banner?'Game banner saved.':'Automatic banners restored.','success');
    }catch(error){if(!signal.aborted)showToast((error as Error).message,'error');}finally{pin.disabled=false;}
  },{signal});
  profile.addEventListener('click',async()=>{
    const {url}=selected();if(!url)return;
    // Reuse the full image already displayed by the viewer, never its metadata thumbnail.
    const image=responsiveArtwork(url,{size:'original',route:'direct'})?.src||url;
    await editProfileImage(image,'Profile background',PROFILE_BACKGROUND_ASPECT,signal,
      async(crop,editorSignal)=>{
        const response=await fetch('/api/proxy/profile/me/background',{method:'PUT',signal:editorSignal,
          headers:{'Content-Type':'application/json'},body:JSON.stringify({image,crop})});
        if(!response.ok)throw new Error('Unable to save background. Please try again.');
        const data=await response.json() as {background_url?:string|null};
        publishProfileImageChange('background',data.background_url||image,crop);
        showToast('Profile background saved.','success');
      });
  },{signal});
  signal.addEventListener('abort',()=>actions.remove(),{once:true});
  return (url?:string,artworkId?:string)=>{if(url!==undefined){saved=url||undefined;savedArtworkId=artworkId;}paint();};
}
